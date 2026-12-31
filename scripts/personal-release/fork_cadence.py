"""Rebase and build on EVERY published upstream nightly, in order, one release per nightly.

Run through `fork_sync.py run --channel nightly --stack --each --build [--track-pr N --pr-port ...]` (sync-upstream.sh
does). Each tick:

1. Lists the published nightlies (ls-remote plus a public-release check) and finds the pending ones: every tag newer than
   the BASELINE, the newest nightly the fork's main already contains (remembered in the state file, or --baseline).
   Several nightlies published between two ticks are all pending; none is skipped or merged into a neighbour.
2. Takes them oldest first. For each: advance the local patch stack onto that exact tag (a real rebase, verified
   against the merge of main and the tag), follow the tracked PR, run the gate, keep the candidate as a LOCAL ref
   (`refs/stack/candidates/<tag>`, never pushed) and hand it to nightly.sh, which pins one source for PC, Android and
   the Mac (release_source.py), writes the release notes and publishes the next 0.2.N. The advanced stack is stored
   before the next tag starts, so every nightly builds on the previous one.
3. Stops at the first tag that cannot finish. A conflict or a failed gate is reported once and waits for a change
   (or --retry); a failed build is retried on later ticks with a growing delay and reported on the first attempt and every
   third after. Later nightlies stay pending: order is the point.
4. Does at most --max-per-run tags, so a tick never runs for hours; the rest continue next tick.

Everything it knows is in the state file, written atomically after each step, so killing it anywhere loses nothing:
a tag that has a verified candidate but no build is built next run without integrating again; a built tag is never
built again. It never pushes, never moves main, and never touches a running service: the only outputs are local refs,
the state/context/report files, and what nightly.sh stages and publishes to the private feed.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from pathlib import Path

import fork_stack
import fork_sync
import resolutions
from fork_sync import (EX_BLOCKED, EX_ERROR, EX_OK, EX_USAGE, Lock, SyncError, block, build_and_record, channel_tags, clone_work,
                       conflict_report, fetch_tag, git, integrate_stack, log, load_state, now, release_published, remote_head,
                       run_gate, save_state, store_candidate, tag_key)

BASELINE_SCAN = 40
WAIT = -1  # a tag is waiting out its retry delay: not a failure, but nothing after it may start


def find_baseline(ctx, args, state: dict, tags: list[tuple[str, str]], fork_head: str) -> str:
    cadence = state.setdefault("cadence", {"baseline": None})
    if args.baseline:
        if args.baseline not in dict(tags):
            raise SyncError(EX_USAGE, f"--baseline {args.baseline} is not a published tag of this channel")
        cadence["baseline"] = args.baseline
    if cadence.get("baseline"):
        return cadence["baseline"]
    scratch = Path(tempfile.mkdtemp(prefix="fork-cadence."))
    try:
        work = scratch / "src"
        clone_work(ctx.repo, ctx.fork_url, ctx.upstream, work)
        for tag, sha in reversed(tags[-BASELINE_SCAN:]):
            fetch_tag(work, tag, sha)
            if git("merge-base", "--is-ancestor", sha, fork_head, cwd=work, check=False).returncode == 0:
                cadence["baseline"] = tag
                log(f"baseline: {tag} is the newest nightly main already contains; later ones are built")
                return tag
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    raise SyncError(EX_ERROR, f"none of the newest {BASELINE_SCAN} tags is contained in main; pass --baseline TAG to say where to start")


def realign_stack(ctx, work: Path, tag: str, tag_sha: str, fork_head: str) -> None:
    """A tag a person merged into main (their resolution of a conflict) is not built, but the stack must follow it: rebuild
    the stack from main on that tag, so the resolution is what the next nightly advances from. Commits the old stack held
    that never reached main (an earlier candidate's PR commits) are not carried over: put them in the merge to keep them."""
    stack = git("rev-parse", "-q", "--verify", fork_stack.STACK_REF, cwd=ctx.repo, check=False).stdout.strip()
    if stack and git("merge-base", "--is-ancestor", tag_sha, stack, cwd=ctx.repo, check=False).returncode == 0:
        return
    fork_stack.publish(ctx.repo, work, tag_sha, f"refs/stack/seen/{tag}", True)
    log(f"{tag}: rebuilding the patch stack from main on this tag, so main's resolution is what later nightlies advance from")
    code = fork_stack.main(["build", "--repo", str(ctx.repo), "--base", tag_sha, "--tip", fork_head, "--replace"])
    if code != 0:
        raise SyncError(EX_ERROR, f"could not rebuild the patch stack from main on {tag}")


def with_recorded_resolutions(ctx, work: Path, tag: str, tag_sha: str, fork_head: str, args):
    """When advancing onto this tag would conflict, use the recorded resolutions, but only if EVERY conflicted path has one written for
    exactly its current inputs; the stack replay must then land on exactly the resolved tree. Otherwise change nothing and say why."""
    if args.reference:
        return args
    git("fetch", "--quiet", "--no-tags", str(ctx.repo), "+refs/stack/*:refs/stack/*", cwd=work, check=False)
    stack = git("rev-parse", "-q", "--verify", fork_stack.STACK_REF, cwd=work, check=False).stdout.strip()
    synced = git("rev-parse", "-q", "--verify", fork_stack.SYNCED_REF, cwd=work, check=False).stdout.strip()
    if not stack or not synced:
        return args
    tree, notes, adapted = resolutions.reference_and_adapted(work, stack, synced, fork_head, tag_sha)
    for note in notes:
        log(f"{tag}: {note}")
    if not tree:
        return args
    resolved = type(args)(**{**vars(args), "reference": tree, "adapted": adapted})
    return resolved


def pending(ctx, tags: list[tuple[str, str]], baseline: str) -> list[tuple[str, str]]:
    floor = tag_key(ctx.channel, baseline)
    out = []
    for tag, sha in tags:
        if tag_key(ctx.channel, tag) <= floor:
            continue
        if not release_published(ctx.upstream, tag):
            break  # a tag whose release is not public yet, and everything after it, waits: order must hold
        out.append((tag, sha))
    return out


def process(ctx, args, state: dict, tags, tag: str, tag_sha: str, fork_head: str) -> int:
    """One tag: integrate, gate, keep the candidate, build. Returns 0, or what the caller should stop with."""
    entry = state["handled"].get(tag, {})
    if entry.get("built"):
        return EX_OK
    if entry.get("retry_after", 0) > time.time() and not args.retry:
        log(f"{tag}: build failed before ({entry.get('last_error')}); next attempt in {int(entry['retry_after'] - time.time())}s")
        return WAIT
    if entry.get("candidate") and entry.get("context"):  # verified earlier, not built yet: build exactly that candidate, integrate nothing again
        log(f"{tag}: building the candidate kept earlier ({entry['candidate'][:12]})")
        return build_and_record(ctx, state, tag, backoff=True)

    # What a blocked tag waits for: main moving, or a recorded resolution landing in this checkout, whichever order they arrive in.
    fingerprint = f"{fork_head}:{tag_sha}:{resolutions.fingerprint()}"
    if state["blocked"] and state["blocked"].get("tag") == tag and state["blocked"].get("fingerprint") == fingerprint and not args.retry:
        log(f"{tag}: still blocked by {state['blocked']['kind']}; already reported (use --retry, change main, or record a resolution)")
        return EX_BLOCKED
    scratch = Path(tempfile.mkdtemp(prefix="fork-cadence."))
    try:
        work = scratch / "src"
        clone_work(ctx.repo, ctx.fork_url, ctx.upstream, work)
        fetch_tag(work, tag, tag_sha)
        if git("merge-base", "--is-ancestor", tag_sha, fork_head, cwd=work, check=False).returncode == 0:
            log(f"{tag}: already in fork main; nothing to build")
            realign_stack(ctx, work, tag, tag_sha, fork_head)
            state["handled"][tag] = {"sha": tag_sha, "status": "current", "fork_head": fork_head, "at": now()}
            state["blocked"] = None
            save_state(ctx.paths, ctx.channel, state)
            return EX_OK
        result = integrate_stack(ctx, work, fork_head, tag, tag_sha, with_recorded_resolutions(ctx, work, tag, tag_sha, fork_head, args))
        log(f"{tag}: {result.kind}; stack: {result.rebase} ({result.rebase_detail})")
        if result.kind == "conflict":
            return block(ctx, state, tag, "conflict", fingerprint, conflict_report(ctx, tag, tag_sha, fork_head, result, "", "stack replay conflict"), False)
        if result.kind == "stack_error":
            return block(ctx, state, tag, "stack", fingerprint, conflict_report(ctx, tag, tag_sha, fork_head, result, "", "stack verification refused"), False)
        if result.kind != "merged" or not result.commit or not result.stack_head:
            raise SyncError(EX_ERROR, f"{tag}: nothing to build from ({result.kind})")
        if not args.no_gate:
            ok, tail = run_gate(work, result.commit, tag_sha)
            if not ok and result.pr_applied:
                log(f"{tag}: gate failed with {len(result.pr_applied)} tracked PR commit(s) applied; retrying without them")
                import fork_pr

                fork_pr.report_review(ctx.paths, args.track_pr, args.pr_slug or fork_pr.slug_of(ctx.upstream), result.pr_plan["head"], tag_sha,
                                      "gate-failed-with-pr", "the gate failed with the PR's new commits applied; this release went ahead without them. "
                                      "Gate output (tail):\n" + tail[-800:], result.pr_applied[:10], False)
                retry = integrate_stack(ctx, work, fork_head, tag, tag_sha, args, with_pr_port=False)
                if retry.kind == "merged":
                    result = retry
                    ok, tail = run_gate(work, result.commit, tag_sha)
            if not ok:
                return block(ctx, state, tag, "gate", fingerprint, conflict_report(ctx, tag, tag_sha, fork_head, result, tail, "gate failed"), False)
        # Everything verified. Store in this order: the advanced stack, the candidate, then the state that says so; a kill between
        # steps leaves a stack that already contains this tag, which the next run replays to the identical candidate.
        fork_stack.store_refs(ctx.repo, work, result.stack_head, fork_head)
        kept = store_candidate(ctx, work, tag, tag_sha, fork_head, result, args)
        state["handled"][tag] = {"sha": tag_sha, "status": "verified", "fork_head": fork_head, "attempts": 0, "at": now(), **kept}
        state["blocked"] = None
        save_state(ctx.paths, ctx.channel, state)
        if args.track_pr and result.pr_plan and (result.pr_plan["action"] != "port-incremental" or result.pr_applied):
            import fork_pr

            fork_pr.mark_checked(ctx.paths, args.track_pr, result.pr_plan)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return build_and_record(ctx, state, tag, backoff=True) if args.build else EX_OK


def cadence(ctx, args) -> int:
    if args.push:
        raise SyncError(EX_USAGE, "--each builds from local candidates and never pushes; drop --push")
    if not args.stack:
        raise SyncError(EX_USAGE, "--each needs --stack: the candidates come from the patch stack")
    with Lock(ctx.paths.lock()):
        tags = channel_tags(ctx.channel, ctx.upstream)
        state = load_state(ctx.paths, ctx.channel)
        for name, sha in tags:
            known = state["handled"].get(name)
            if known and known["sha"] != sha:
                raise SyncError(fork_sync.EX_MOVED, f"{name} was {known['sha'][:12]} and is now {sha[:12]}; refusing to build a moved tag")
        fork_head = remote_head(ctx.fork_url, "refs/heads/main")
        baseline = find_baseline(ctx, args, state, tags, fork_head)
        todo = [item for item in pending(ctx, tags, baseline) if not state["handled"].get(item[0], {}).get("built")]
        if args.dry_run:
            print(json.dumps({"baseline": baseline, "pending": [t for t, _ in todo], "fork_main": fork_head}, indent=2))
            return EX_OK
        save_state(ctx.paths, ctx.channel, state)  # the baseline is durable from the first tick
        if not todo:
            log(f"nothing pending after {baseline}")
            return EX_OK
        log(f"{len(todo)} nightly(s) pending after {baseline}: {', '.join(t for t, _ in todo[:6])}{' …' if len(todo) > 6 else ''}")
        done = 0
        for tag, sha in todo:
            if done >= args.max_per_run:
                log(f"reached --max-per-run {args.max_per_run}; {len(todo) - done} left for the next tick")
                break
            code = process(ctx, args, state, tags, tag, sha, fork_head)
            if code != EX_OK:
                return EX_OK if code == WAIT else code  # strict order: nothing after a tag that is not done
            done += 1
            fork_head = remote_head(ctx.fork_url, "refs/heads/main")  # people may have pushed meanwhile
        return EX_OK
