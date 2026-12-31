#!/usr/bin/env python3
"""Keep the personal T3 fork current with upstream releases of one explicit channel.

    fork_sync.py detect --channel nightly            read-only: matching upstream tags and what is pending
    fork_sync.py run    --channel nightly [--dry-run] [--push] [--build] [--retry]
    fork_sync.py status --channel nightly
    fork_sync.py promote --channel nightly --tag <tag>   fast-forward main to a published candidate

Nothing here is scheduled by itself, never force-pushes and never touches the working checkout:
every run integrates in a throwaway clone. `run` leaves origin/main alone. A clean result is pushed
(only with --push) to a NEW ref, `sync/<channel>/<tag>`; `promote` is the only command that moves
main, and only by fast-forward.

Channels are matched on upstream TAG NAMES, never on release titles or prerelease flags, and a
channel is always chosen explicitly so a rename upstream cannot silently switch what is followed:

    nightly      vX.Y.Z-nightly.YYYYMMDD.N   scheduled prereleases (the existing nightly.sh feed)
    stable       vX.Y.Z                      promoted releases
    play-alpha   android-beta-N              the Google Play *Alpha* track mirror (the only upstream
                                             artifact that is called Alpha; the tag says "beta")

A channel with no matching tags is an error, not a no-op: `--channel alpha` is rejected on purpose.

Integration is a real merge (what nightly.sh does) plus a rebase rehearsal. The rebase replays the
fork's own commits onto the tag in the same clone; it is only reported as publishable when it
finishes without conflicts AND lands on exactly the merge's tree, because replaying commit by commit
loses conflict resolutions that earlier upstream merges hold. Release builds always use the merge.

Exit codes: 0 ok / nothing to do, 2 usage, 3 channel empty, 4 upstream tag moved, 5 blocked
(conflict or failed gate, reported once per fingerprint), 75 another run holds the lock.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

EX_OK, EX_ERROR, EX_USAGE, EX_EMPTY, EX_MOVED, EX_BLOCKED, EX_BUSY = 0, 1, 2, 3, 4, 5, 75

CHANNELS: dict[str, re.Pattern[str]] = {
    "nightly": re.compile(r"^v(\d+)\.(\d+)\.(\d+)-nightly\.(\d{8})\.(\d+)$"),
    "stable": re.compile(r"^v(\d+)\.(\d+)\.(\d+)$"),
    "play-alpha": re.compile(r"^android-beta-(\d+)$"),
}
STATE_VERSION = 1
IDENTITY = {
    "GIT_AUTHOR_NAME": "fork-sync",
    "GIT_AUTHOR_EMAIL": "fork-sync@localhost",
    "GIT_COMMITTER_NAME": "fork-sync",
    "GIT_COMMITTER_EMAIL": "fork-sync@localhost",
}


class SyncError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def log(message: str) -> None:
    print(f"fork-sync: {message}", file=sys.stderr, flush=True)


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def git(*args: str, cwd: str | Path | None = None, check: bool = True, env: dict[str, str] | None = None):
    full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", **(env or {})}
    proc = subprocess.run(["git", *args], cwd=cwd, env=full_env, text=True, capture_output=True)
    if check and proc.returncode != 0:
        raise SyncError(EX_ERROR, f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()[-600:]}")
    return proc


def retry(action, attempts: int = 3, delay: float = 2.0):
    for attempt in range(1, attempts + 1):
        try:
            return action()
        except SyncError:
            if attempt == attempts:
                raise
            time.sleep(delay * attempt)


# --- Channels and tags -------------------------------------------------------------------------


def channel_pattern(channel: str) -> re.Pattern[str]:
    try:
        return CHANNELS[channel]
    except KeyError:
        raise SyncError(
            EX_USAGE,
            f"unknown channel {channel!r}; choose one of {', '.join(sorted(CHANNELS))}. "
            "Upstream publishes no tag or release named alpha: the only Alpha is the Google Play track "
            "that mirrors to android-beta-N tags (--channel play-alpha).",
        ) from None


def tag_key(channel: str, name: str) -> tuple[int, ...]:
    match = channel_pattern(channel).match(name)
    if not match:
        raise ValueError(name)
    return tuple(int(part) for part in match.groups())


def list_upstream_tags(upstream: str) -> dict[str, str]:
    """Every upstream tag name -> commit sha (peeled for annotated tags), from one ls-remote."""
    out = retry(lambda: git("ls-remote", "--tags", upstream).stdout)
    tags: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, ref = line.partition("\t")
        if not ref.startswith("refs/tags/"):
            continue
        name = ref[len("refs/tags/"):]
        if name.endswith("^{}"):
            peeled[name[:-3]] = sha
        else:
            tags[name] = sha
    tags.update(peeled)
    return tags


def channel_tags(channel: str, upstream: str) -> list[tuple[str, str]]:
    """Matching (tag, sha) pairs, oldest first. Empty is an error so a wrong channel never looks idle."""
    pattern = channel_pattern(channel)
    found = [(name, sha) for name, sha in list_upstream_tags(upstream).items() if pattern.match(name)]
    if not found:
        raise SyncError(EX_EMPTY, f"upstream has no tags for channel {channel!r}; nothing was changed")
    return sorted(found, key=lambda item: tag_key(channel, item[0]))


def release_published(upstream: str, tag: str) -> bool:
    """Upstream creates the tag before the release goes public (drafts first); only follow public ones.

    Non-GitHub upstreams (tests, mirrors) have no release API and count as published."""
    match = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?/?$", upstream)
    if not match or os.environ.get("T3_FORK_SYNC_SKIP_RELEASE_CHECK") == "1":
        return True
    proc = subprocess.run(["gh", "release", "view", tag, "--repo", match.group(1), "--json", "isDraft", "--jq", ".isDraft"],
                          text=True, capture_output=True)
    if proc.returncode == 0:
        return proc.stdout.strip() == "false"
    if "not found" in proc.stderr.lower():
        return False
    raise SyncError(EX_ERROR, f"cannot check the release for {tag}: {proc.stderr.strip()[-300:]}")


def newest_published(tags: list[tuple[str, str]], upstream: str, depth: int = 5) -> tuple[list[tuple[str, str]], str, str]:
    """Trim tags newer than the newest public release (at most `depth` back); returns (tags, newest, sha)."""
    for index in range(len(tags) - 1, max(len(tags) - 1 - depth, -1), -1):
        if release_published(upstream, tags[index][0]):
            kept = tags[: index + 1]
            return kept, kept[-1][0], kept[-1][1]
    raise SyncError(EX_EMPTY, f"none of the newest {depth} tags has a public release yet; will retry next run")


# --- State, lock, reports ----------------------------------------------------------------------


@dataclass
class Paths:
    root: Path

    def state(self, channel: str) -> Path:
        return self.root / f"{channel}.json"

    def lock(self) -> Path:
        return self.root / "sync.lock"

    def reports(self) -> Path:
        return self.root / "reports"


def load_state(paths: Paths, channel: str) -> dict:
    try:
        state = json.loads(paths.state(channel).read_text())
    except FileNotFoundError:
        return {"version": STATE_VERSION, "channel": channel, "handled": {}, "blocked": None}
    if state.get("version") != STATE_VERSION or state.get("channel") != channel:
        raise SyncError(EX_ERROR, f"{paths.state(channel)} has an unexpected shape; refusing to guess")
    return state


def save_state(paths: Paths, channel: str, state: dict) -> None:
    paths.root.mkdir(parents=True, exist_ok=True)
    target = paths.state(channel)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, target)


class Lock:
    """Non-blocking exclusive lock: a second run exits 75 instead of queueing or racing."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(path, "w")

    def __enter__(self):
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncError(EX_BUSY, "another fork-sync run holds the lock") from None
        return self

    def __exit__(self, *_exc):
        self.handle.close()


def write_report(paths: Paths, channel: str, tag: str, kind: str, body: str) -> Path:
    paths.reports().mkdir(parents=True, exist_ok=True)
    path = paths.reports() / f"{channel}-{tag}-{kind}.md"
    path.write_text(body)
    return path


def notify(report: Path) -> None:
    """Hand a new report to the Improvement Lead through whatever T3_FORK_SYNC_REPORT_CMD wires up."""
    command = os.environ.get("T3_FORK_SYNC_REPORT_CMD")
    if not command:
        log(f"report written: {report} (set T3_FORK_SYNC_REPORT_CMD to forward it)")
        return
    proc = subprocess.run([command, str(report)], text=True, capture_output=True)
    if proc.returncode != 0:
        log(f"report command failed ({proc.returncode}): {proc.stderr.strip()[-300:]}")


# --- Integration -------------------------------------------------------------------------------


@dataclass
class Integration:
    kind: str  # fast_forward | merged | conflict
    commit: str | None
    conflicts: list[str]
    rebase: str  # equivalent | diverges | conflict | skipped
    rebase_commit: str | None
    rebase_detail: str


def clone_work(repo: Path, fork_url: str, upstream_url: str, work: Path) -> None:
    git("clone", "--quiet", "--local", "--no-checkout", str(repo), str(work))
    git("remote", "set-url", "origin", fork_url, cwd=work)
    git("remote", "add", "upstream", upstream_url, cwd=work)
    retry(lambda: git("fetch", "--quiet", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main", cwd=work))


def fetch_tag(work: Path, tag: str, expected_sha: str) -> None:
    retry(lambda: git("fetch", "--quiet", "--no-tags", "upstream", f"+refs/tags/{tag}:refs/sync/tag", cwd=work))
    got = git("rev-parse", "refs/sync/tag^{commit}", cwd=work).stdout.strip()
    if got != expected_sha:
        raise SyncError(EX_MOVED, f"{tag} moved while fetching ({expected_sha[:12]} -> {got[:12]})")


def integrate(work: Path, fork_head: str, tag: str, tag_sha: str) -> Integration:
    if git("merge-base", "--is-ancestor", fork_head, tag_sha, cwd=work, check=False).returncode == 0:
        return Integration("fast_forward", tag_sha, [], "skipped", None, "fork has no commits upstream lacks")
    merged = git("merge-tree", "--write-tree", "--name-only", "--no-messages", fork_head, tag_sha, cwd=work, check=False)
    lines = merged.stdout.splitlines()
    if merged.returncode == 1:
        files = [line for line in lines[1:] if line]
        return Integration("conflict", None, files, "skipped", None, "merge conflicts; rebase not attempted")
    if merged.returncode != 0:
        raise SyncError(EX_ERROR, f"git merge-tree failed: {merged.stderr.strip()[-400:]}")
    tree = lines[0]
    commit = git(
        "commit-tree", tree, "-p", fork_head, "-p", tag_sha, "-m", f"merge: integrate upstream {tag}",
        cwd=work, env=IDENTITY,
    ).stdout.strip()
    rebase, rebase_commit, detail = rehearse_rebase(work, fork_head, tag_sha, tree)
    return Integration("merged", commit, [], rebase, rebase_commit, detail)


def rehearse_rebase(work: Path, fork_head: str, tag_sha: str, merge_tree: str) -> tuple[str, str | None, str]:
    """Replay the fork's own commits onto the tag with a private rerere cache; always leaves the clone clean."""
    base = git("merge-base", fork_head, tag_sha, cwd=work).stdout.strip()
    env = {**IDENTITY, "GIT_EDITOR": "true", "GIT_SEQUENCE_EDITOR": "true"}
    git("checkout", "--quiet", "--detach", fork_head, cwd=work)
    proc = git("-c", "rerere.enabled=true", "-c", "rerere.autoupdate=true", "rebase", "--onto", tag_sha, base,
               cwd=work, check=False, env=env)
    if proc.returncode != 0:
        stopped = git("rev-parse", "--short=12", "REBASE_HEAD", cwd=work, check=False).stdout.strip()
        files = git("diff", "--name-only", "--diff-filter=U", cwd=work, check=False).stdout.split()
        subject = git("log", "-1", "--format=%s", "REBASE_HEAD", cwd=work, check=False).stdout.strip()
        git("rebase", "--abort", cwd=work, check=False)
        git("reset", "--quiet", "--hard", cwd=work, check=False)
        return "conflict", None, f"replay stopped at {stopped} ({subject}) on {len(files)} files: {', '.join(files[:8])}"
    head = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    tree = git("rev-parse", "HEAD^{tree}", cwd=work).stdout.strip()
    if tree == merge_tree:
        return "equivalent", head, "rebased history has exactly the merge's tree"
    changed = git("diff", "--shortstat", head, merge_tree, cwd=work, check=False).stdout.strip()
    return "diverges", head, f"rebased tree differs from the merge's tree ({changed or 'unknown'})"


def run_gate(work: Path, commit: str, tag_sha: str) -> tuple[bool, str]:
    """Run the release gate against the candidate in its own worktree. Default: scripts/personal-release/gate.sh."""
    command = os.environ.get("T3_FORK_SYNC_GATE_CMD")
    tree = work.parent / "gate-tree"
    git("worktree", "add", "--quiet", "--detach", str(tree), commit, cwd=work)
    try:
        argv = ["bash", "-c", command, "gate", tag_sha] if command else ["bash", str(tree / "scripts/personal-release/gate.sh"), tag_sha]
        proc = subprocess.run(argv, cwd=tree, text=True, capture_output=True)
        return proc.returncode == 0, (proc.stdout + proc.stderr)[-2500:]
    finally:
        git("worktree", "remove", "--force", str(tree), cwd=work, check=False)


# --- Commands ----------------------------------------------------------------------------------


@dataclass
class Context:
    repo: Path
    paths: Paths
    channel: str
    upstream: str
    fork_url: str


def make_context(args) -> Context:
    repo = Path(args.repo).resolve()
    upstream = args.upstream or git("remote", "get-url", "upstream", cwd=repo).stdout.strip()
    fork_url = args.fork or git("remote", "get-url", "origin", cwd=repo).stdout.strip()
    return Context(repo, Paths(Path(args.state_dir).expanduser()), args.channel, upstream, fork_url)


def remote_head(url: str, ref: str) -> str:
    out = retry(lambda: git("ls-remote", url, ref).stdout)
    sha = out.split("\t")[0].strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise SyncError(EX_ERROR, f"cannot resolve {ref} on {url}")
    return sha


def cmd_detect(ctx: Context, _args) -> int:
    tags = channel_tags(ctx.channel, ctx.upstream)
    state = load_state(ctx.paths, ctx.channel)
    tags, newest, sha = newest_published(tags, ctx.upstream)
    handled = state["handled"].get(newest)
    print(json.dumps({
        "channel": ctx.channel,
        "matching": len(tags),
        "newest": newest,
        "sha": sha,
        "handled": handled,
        "blocked": state["blocked"],
        "recent": [name for name, _ in tags[-5:]],
    }, indent=2))
    return EX_OK


def cmd_status(ctx: Context, _args) -> int:
    print(json.dumps(load_state(ctx.paths, ctx.channel), indent=2, sort_keys=True))
    return EX_OK


def block(ctx: Context, state: dict, tag: str, kind: str, fingerprint: str, body: str, dry_run: bool) -> int:
    already = state["blocked"] and state["blocked"].get("fingerprint") == fingerprint
    if already:
        log(f"{tag}: still blocked by {kind}; already reported (use --retry to recheck)")
        return EX_BLOCKED
    if dry_run:
        print(body)
        return EX_BLOCKED
    report = write_report(ctx.paths, ctx.channel, tag, kind, body)
    state["blocked"] = {"tag": tag, "kind": kind, "fingerprint": fingerprint, "at": now(), "report": str(report)}
    save_state(ctx.paths, ctx.channel, state)
    notify(report)
    return EX_BLOCKED


def conflict_report(ctx: Context, tag: str, tag_sha: str, fork_head: str, result: Integration | None, gate_log: str, kind: str) -> str:
    lines = [
        f"# Fork sync blocked: {kind}",
        "",
        f"- channel: `{ctx.channel}`",
        f"- upstream tag: `{tag}` ({tag_sha})",
        f"- fork main: `{fork_head}`",
        f"- time: {now()}",
        "- no release, push or state change was made; existing releases are unaffected",
        "",
    ]
    if result and result.conflicts:
        lines += ["## Conflicted files", "", *[f"- `{name}`" for name in result.conflicts], ""]
    if gate_log:
        lines += ["## Gate output (tail)", "", "```", gate_log.strip(), "```", ""]
    lines += [
        "## Resolve",
        "",
        f"1. `git fetch upstream tag {tag}` in a scratch worktree of main, then `git merge {tag}` and resolve.",
        "2. Land the resolution on main (a normal merge commit). The next run sees the tag in main and goes quiet.",
        "3. Or `fork_sync.py run --retry` after changing main; a changed main re-attempts automatically.",
        "",
    ]
    return "\n".join(lines)


def cmd_run(ctx: Context, args) -> int:
    with Lock(ctx.paths.lock()):
        tags = channel_tags(ctx.channel, ctx.upstream)
        state = load_state(ctx.paths, ctx.channel)
        for name, sha in tags:
            known = state["handled"].get(name)
            if known and known["sha"] != sha:
                raise SyncError(EX_MOVED, f"{name} was {known['sha'][:12]} and is now {sha[:12]}; refusing to build a moved tag")
        tags, tag, tag_sha = newest_published(tags, ctx.upstream)
        fork_head = remote_head(ctx.fork_url, "refs/heads/main")
        known = state["handled"].get(tag)
        if not args.retry and known and known["status"] in ("current", "published", "verified") and known.get("fork_head") == fork_head:
            if args.build and not known.get("built") and not args.dry_run:
                return build_and_record(ctx, state, tag)
            log(f"{tag}: nothing to do ({known['status']}{', built' if known.get('built') else ''})")
            return EX_OK
        fingerprint = f"{fork_head}:{tag_sha}"
        if args.retry:
            state["blocked"] = None
        elif state["blocked"] and state["blocked"].get("fingerprint") == fingerprint:
            log(f"{tag}: still blocked by {state['blocked']['kind']}; already reported (use --retry to recheck)")
            return EX_BLOCKED

        scratch = Path(tempfile.mkdtemp(prefix="fork-sync."))
        try:
            work = scratch / "src"
            clone_work(ctx.repo, ctx.fork_url, ctx.upstream, work)
            fetch_tag(work, tag, tag_sha)
            if git("merge-base", "--is-ancestor", tag_sha, fork_head, cwd=work, check=False).returncode == 0:
                log(f"{tag}: already in fork main")
                superseded(state, tags, tag, "current", tag_sha, fork_head, None)
                state["blocked"] = None
                if args.dry_run:
                    return EX_OK
                save_state(ctx.paths, ctx.channel, state)
                return build_and_record(ctx, state, tag) if args.build else EX_OK

            result = integrate(work, fork_head, tag, tag_sha)
            log(f"{tag}: {result.kind}; rebase rehearsal: {result.rebase} ({result.rebase_detail})")
            if result.kind == "conflict":
                body = conflict_report(ctx, tag, tag_sha, fork_head, result, "", "merge conflict")
                return block(ctx, state, tag, "conflict", fingerprint, body, args.dry_run)
            assert result.commit
            if not args.no_gate:
                ok, tail = run_gate(work, result.commit, tag_sha)
                if not ok:
                    body = conflict_report(ctx, tag, tag_sha, fork_head, result, tail, "gate failed")
                    return block(ctx, state, tag, "gate", fingerprint, body, args.dry_run)

            candidate_ref = f"refs/heads/sync/{ctx.channel}/{tag}"
            rebased_ref = f"refs/heads/sync-rebased/{ctx.channel}/{tag}"
            if args.dry_run:
                print(json.dumps({"tag": tag, "candidate": result.commit, "rebase": result.rebase}, indent=2))
                return EX_OK
            if args.push:
                push_new_ref(work, result.commit, candidate_ref)
                if result.rebase == "equivalent" and result.rebase_commit:
                    push_new_ref(work, result.rebase_commit, rebased_ref)
            superseded(state, tags, tag, "published" if args.push else "verified", tag_sha, fork_head, result)
            state["blocked"] = None
            save_state(ctx.paths, ctx.channel, state)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

        return build_and_record(ctx, state, tag) if args.build else EX_OK


def build_and_record(ctx: Context, state: dict, tag: str) -> int:
    """Hand the tag to the release build once; a failed build is retried by the next run."""
    code = start_build(ctx, tag)
    if code == 0:
        state["handled"][tag]["built"] = True
        save_state(ctx.paths, ctx.channel, state)
    else:
        log(f"{tag}: build exited {code}; the next run will retry it")
    return code


def superseded(state: dict, tags: list[tuple[str, str]], tag: str, status: str, sha: str, fork_head: str, result: Integration | None) -> None:
    """Record the newest tag and mark every older unhandled tag as covered by it (catch-up in one step)."""
    for name, other_sha in tags:
        if name != tag and name not in state["handled"] and tags.index((name, other_sha)) < tags.index((tag, sha)):
            state["handled"][name] = {"sha": other_sha, "status": "superseded", "by": tag, "at": now()}
    state["handled"][tag] = {
        "sha": sha,
        "status": status,
        "fork_head": fork_head,
        "candidate": result.commit if result else None,
        "rebase": result.rebase if result else None,
        "at": now(),
    }


def push_new_ref(work: Path, commit: str, ref: str) -> None:
    """Create ref on origin. A different commit already there is an error: never force, never overwrite."""
    existing = git("ls-remote", "origin", ref, cwd=work).stdout.split("\t")[0].strip()
    if existing == commit:
        return
    if existing:
        raise SyncError(EX_ERROR, f"{ref} already exists at {existing[:12]}, not {commit[:12]}; leaving it alone")
    retry(lambda: git("push", "--quiet", "origin", f"{commit}:{ref}", cwd=work))


def start_build(ctx: Context, tag: str) -> int:
    script = Path(os.environ.get("T3_FORK_SYNC_BUILD_SCRIPT") or ctx.repo / "scripts/personal-release/nightly.sh")
    env = {**os.environ, "T3_PERSONAL_UPSTREAM_TAG": tag}
    log(f"handing {tag} to nightly.sh (it keeps its own build lock and skips a release it already built)")
    return subprocess.run(["bash", str(script)], env=env).returncode


def cmd_promote(ctx: Context, args) -> int:
    """Fast-forward origin/main to a published merge candidate. Never rewrites history."""
    with Lock(ctx.paths.lock()):
        ref = f"refs/heads/sync/{ctx.channel}/{args.tag}"
        scratch = Path(tempfile.mkdtemp(prefix="fork-sync-promote."))
        try:
            work = scratch / "src"
            git("clone", "--quiet", "--local", "--no-checkout", str(ctx.repo), str(work))
            git("remote", "set-url", "origin", ctx.fork_url, cwd=work)
            retry(lambda: git("fetch", "--quiet", "--no-tags", "origin", f"+{ref}:refs/sync/candidate", "+refs/heads/main:refs/sync/main", cwd=work))
            if git("merge-base", "--is-ancestor", "refs/sync/main", "refs/sync/candidate", cwd=work, check=False).returncode != 0:
                raise SyncError(
                    EX_BLOCKED,
                    "main is not an ancestor of the candidate (main moved, or the candidate is a rewrite). "
                    "Re-run `run --push` for a fresh candidate; rewriting main needs an explicit decision and is not supported here.",
                )
            retry(lambda: git("push", "--quiet", "origin", "refs/sync/candidate:refs/heads/main", cwd=work))
            log(f"main fast-forwarded to {args.tag}")
            return EX_OK
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["detect", "run", "status", "promote"])
    parser.add_argument("--channel", required=True)
    parser.add_argument("--repo", default=str(Path.home() / "Projects/t3code-personal"))
    parser.add_argument("--upstream", help="override the upstream remote URL")
    parser.add_argument("--fork", help="override the fork remote URL")
    parser.add_argument("--state-dir", default=str(Path.home() / ".local/share/t3-personal/fork-sync"))
    parser.add_argument("--dry-run", action="store_true", help="integrate and gate in a scratch clone; write and push nothing")
    parser.add_argument("--push", action="store_true", help="publish the candidate to sync/<channel>/<tag> on origin (new refs only)")
    parser.add_argument("--build", action="store_true", help="after success, hand the tag to nightly.sh")
    parser.add_argument("--retry", action="store_true", help="recheck a blocked tag even if nothing changed")
    parser.add_argument("--no-gate", action="store_true")
    parser.add_argument("--tag", help="promote: the upstream tag whose candidate to fast-forward main to")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    try:
        channel_pattern(args.channel)
        if args.command == "promote" and not args.tag:
            raise SyncError(EX_USAGE, "promote needs --tag")
        ctx = make_context(args)
        return {"detect": cmd_detect, "run": cmd_run, "status": cmd_status, "promote": cmd_promote}[args.command](ctx, args)
    except SyncError as error:
        log(str(error))
        return error.code


if __name__ == "__main__":
    sys.exit(main())
