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

Stack mode (`--stack`, opt-in, needs the local stack from fork_stack.py): instead of merging, the fork's own
commits are advanced onto the tag as a real linear rebase (fork_stack.py) and what is published is one
join commit, parents (previous main, the exact tag), tree of the verified stack. The rewritten stack commits
stay on this machine and never become public ancestors; main still moves only through `promote`. A
conflicting feature commit is replaced by its port with `--port OLD=NEW`, or the whole result is pinned to a
tree a person resolved with `--reference`. `--stack --build` builds from the published candidate.

`--track-pr N` also follows an upstream PR the fork carries (fork_pr.py): a merged, verified PR retires its port
(legacy and incremental, unless that would lose a fork adaptation); an open PR is planned against the stack as advanced
to the tag, and with `--pr-port` its clean new commits are applied on top so the candidate and its gate contain them.
A review, a conflict or a failed gate never blocks the upstream sync and never moves the stack or the PR ledger.

Exit codes: 0 ok / nothing to do, 2 usage, 3 channel empty, 4 upstream tag moved, 5 blocked
(conflict or failed gate, reported once per fingerprint), 75 another run holds the lock.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import fnmatch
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

import fork_stack

if __name__ == "__main__":  # a late `import fork_sync` (from fork_pr) must see this module, not load a second copy
    sys.modules.setdefault("fork_sync", sys.modules["__main__"])

EX_OK, EX_ERROR, EX_USAGE, EX_EMPTY, EX_MOVED, EX_BLOCKED, EX_BUSY = 0, 1, 2, 3, 4, 5, 75

CHANNELS: dict[str, re.Pattern[str]] = {
    "nightly": re.compile(r"^v(\d+)\.(\d+)\.(\d+)-nightly\.(\d{8})\.(\d+)$"),
    "stable": re.compile(r"^v(\d+)\.(\d+)\.(\d+)$"),
    "play-alpha": re.compile(r"^android-beta-(\d+)$"),
}
STATE_VERSION = 1
NO_SIGNING = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "commit.gpgsign", "GIT_CONFIG_VALUE_0": "false"}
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
    full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", **NO_SIGNING, **(env or {})}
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
    stack_head: str | None = None
    pr_plan: dict | None = None
    pr_applied: list | None = None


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


def integrate_stack(ctx: "Context", work: Path, fork_head: str, tag: str, tag_sha: str, args, with_pr_port: bool = True) -> Integration:
    """Advance the local patch stack onto the tag and publish only a two-parent join of (main, tag).

    The stack is a real rebase of the fork's commits; what becomes public is one ordinary-looking merge
    commit whose content is the verified stack tree, so the stack's rewritten commits never leave this machine.

    With --track-pr the tracked upstream PR is consulted: a merged, verified PR retires its port before the
    advance; an open PR is planned against the advanced stack and, with --pr-port, its clean new commits are
    applied on top so the candidate (and its gate) really contains them."""
    if git("merge-base", "--is-ancestor", fork_head, tag_sha, cwd=work, check=False).returncode == 0:
        return Integration("fast_forward", tag_sha, [], "skipped", None, "fork has no commits upstream lacks")
    retry(lambda: git("fetch", "--quiet", "--no-tags", str(ctx.repo), "+refs/stack/*:refs/stack/*", cwd=work))
    stack = git("rev-parse", "-q", "--verify", fork_stack.STACK_REF, cwd=work, check=False).stdout.strip()
    if not stack:
        raise SyncError(EX_ERROR, f"--stack needs the local patch stack ({fork_stack.STACK_REF}); run fork_stack.py build first")
    synced = git("rev-parse", "-q", "--verify", fork_stack.SYNCED_REF, cwd=work, check=False).stdout.strip() or None
    ports = fork_stack.parse_ports(ctx.repo, args.port)
    tracker = PrTracker(ctx, work, args, tag_sha) if args.track_pr else None
    pr_plan = tracker.before_advance(stack, ports) if tracker else None
    try:
        plan = fork_stack.plan_advance(
            work, stack=stack, synced=synced, onto=tag_sha, main=fork_head, reference=args.reference,
            ports=ports, adapted=frozenset(getattr(args, "adapted", None) or ()))
        dropped = [old for old, new in ports.items() if new == fork_stack.DROP]
        if tracker and dropped:
            tracker.protect_adaptations(plan, fork_head, dropped)
        head, applied = plan.result.head, []
        if tracker and not pr_plan:
            pr_plan, head, applied = tracker.after_advance(plan.result.head, with_pr_port and getattr(args, "pr_port", False))
        commit = fork_stack.make_join(work, main=fork_head, target=tag_sha, stack=head,
                                      message=f"merge: integrate upstream {tag}")
    except fork_stack.StackError as error:
        if error.code == fork_stack.EX_CONFLICT:
            return Integration("conflict", None, error.files, "stack:conflict", None, str(error))
        if error.code in (fork_stack.EX_DIVERGED, fork_stack.EX_ERROR):
            return Integration("stack_error", None, [], "stack:refused", None, str(error))
        raise SyncError(EX_ERROR, str(error)) from error
    if commit is None:
        return Integration("stack_error", None, [], "stack:refused", None, "the join would add nothing to main")
    detail = f"{len(plan.result.outcomes)} stack commits, verified {plan.mode}" + (f", absorbed {len(plan.absorbed)} from main" if plan.absorbed else "")
    if applied:
        detail += f", {len(applied)} PR commit(s) ported on top"
    return Integration("merged", commit, [], f"stack:{plan.mode}", None, detail, stack_head=head,
                       pr_plan=pr_plan.as_json() if pr_plan else None, pr_applied=applied)


class PrTracker:
    """The tracked upstream PR during one stack sync. Advisory except where it is verified and eligible: it never
    blocks the upstream sync, and it moves no ledger (that happens only after a successful run)."""

    def __init__(self, ctx: "Context", work: Path, args, tag_sha: str):
        import fork_pr  # late: fork_pr imports this module

        self.fork_pr, self.ctx, self.work, self.args, self.onto = fork_pr, ctx, work, args, tag_sha
        self.number = args.track_pr
        self.options = argparse.Namespace(slug=getattr(args, "pr_slug", None), pr_info=args.pr_info, seed_from=args.pr_seed_from,
                                          ported_head=args.pr_ported_head, scope=args.pr_scope, config=getattr(args, "pr_config", None))
        self.slug = self.options.slug or fork_pr.slug_of(ctx.upstream)
        self.key = f"{self.slug}#{self.number}"
        self.config = None
        self.head = ""
        try:
            self.info = fork_pr.pr_info(ctx.upstream, self.number, args.pr_info)
            self.config = fork_pr.load_config(self.options.config, self.key)
        except SyncError as error:
            log(f"PR #{self.number}: tracking unavailable this run ({error}); syncing without it")
            self.info = None

    def plan(self, stack: str | None):
        try:
            plan = self.fork_pr.plan_in_work(self.work, self.ctx.repo, self.ctx.upstream, self.ctx.paths, self.options, self.onto, self.number, stack=stack)
        except (SyncError, fork_stack.StackError) as error:
            log(f"PR #{self.number}: tracking unavailable this run ({error}); syncing without it")
            return None
        log(f"PR #{self.number}: {plan.action}: {plan.reason}")
        ledger = self.fork_pr.load_ledger(self.ctx.paths, self.number)
        self.fork_pr.report_once(self.ctx.paths, plan, self.slug, ledger, self.args.dry_run)
        if not self.args.dry_run and plan.action == "review":
            self.fork_pr.save_ledger(self.ctx.paths, self.number, ledger)  # only the once-per-problem report marker
        return plan

    def before_advance(self, stack: str, ports: dict):
        """A merged (or closed) PR is settled before the advance, because retiring its port changes what is replayed."""
        if not self.info or self.info.state == "OPEN":
            return None
        plan = self.plan(stack)
        self.head = plan.head if plan else ""
        if plan and plan.action == "drop":
            for old in plan.drop:
                ports[old] = fork_stack.DROP
        return plan

    def after_advance(self, advanced: str, port: bool):
        """An open PR is planned against the stack as it now stands on the target; clean new commits are applied on top."""
        if not self.info:
            return None, advanced, []
        plan = self.plan(advanced)
        self.head = plan.head if plan else ""
        if not plan or plan.action != "port-incremental" or not port:
            return plan, advanced, []
        commits = plan.source["commits"]
        try:
            head = self.fork_pr.apply_commits(self.work, advanced, commits, self.config, slug=self.slug, number=self.number, head=plan.head)
        except (self.fork_pr.PortConflict, SyncError, fork_stack.StackError) as error:
            detail = f"applying the PR's new commits failed: {error}"
            log(f"PR #{self.number}: {detail}; syncing without them")
            self.fork_pr.report_review(self.ctx.paths, self.number, self.slug, plan.head, self.onto, "port-failed", detail,
                                       list(getattr(error, "files", []) or []), self.args.dry_run)
            plan.action, plan.reason = "review", detail
            return plan, advanced, []
        log(f"PR #{self.number}: ported {len(commits)} PR commit(s) on top of the stack")
        return plan, head, commits

    def protect_adaptations(self, plan, fork_head: str, dropped: list[str]) -> None:
        """Retiring a port must not silently replace the fork's own version of a file. Where the merge of main and the
        target cannot vouch for a path (it conflicts), the path has to be identical to the fork's or accepted in the config."""
        if plan.mode != "partial" or not self.config:
            return
        accepted = [g for entry in self.config.accept_upstream_paths for g in entry["paths"]]
        candidate = fork_stack.tree_of(self.work, plan.result.head)
        touched_by_port = {f for old in dropped for f in self.fork_pr.touched(self.work, old)}
        at_risk = []
        for path in plan.conflicted:
            if path not in touched_by_port or any(fnmatch.fnmatch(path, g) for g in accepted):
                continue
            ours = git("rev-parse", "-q", "--verify", f"{fork_head}:{path}", cwd=self.work, check=False).stdout.strip()
            theirs = git("rev-parse", "-q", "--verify", f"{candidate}:{path}", cwd=self.work, check=False).stdout.strip()
            if ours != theirs:
                at_risk.append(path)
        if at_risk:
            self.fork_pr.report_review(self.ctx.paths, self.number, self.slug, self.head, self.onto, "adaptation-at-merge",
                                       f"retiring the port would replace the fork's version of {len(at_risk)} file(s) that upstream's merge conflicts "
                                       "with; accept upstream's version in tracked-prs.json accept_upstream_paths or re-apply the adaptation first",
                                       at_risk[:30], self.args.dry_run)
            raise fork_stack.StackError(fork_stack.EX_DIVERGED,
                                        f"retiring the PR port would lose the fork's version of {len(at_risk)} file(s): {', '.join(at_risk[:6])}")


def store_candidate(ctx: "Context", work: Path, tag: str, tag_sha: str, fork_head: str, result: Integration, args) -> dict:
    """Keep a candidate where its build can find it: a local ref that is never pushed, plus the context the release notes need.

    The candidate's tree is what every build target reproduces (see release_source.py); nothing about it becomes public."""
    fork_stack.publish(ctx.repo, work, result.commit, f"refs/stack/candidates/{tag}", True)
    context = {"tag": tag, "upstream": tag_sha, "candidate": result.commit, "stack_head": result.stack_head or "", "fork": fork_head,
               "tree": fork_stack.tree_of(work, result.commit), "pr": None}
    if getattr(args, "track_pr", None) and result.pr_plan:
        import fork_pr

        slug = getattr(args, "pr_slug", None) or fork_pr.slug_of(ctx.upstream)
        context["pr"] = {"number": args.track_pr, "key": f"{slug}#{args.track_pr}", "plan": result.pr_plan, "applied": result.pr_applied or []}
    path = ctx.paths.root / "context" / f"{tag}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(context, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)
    return {"candidate": result.commit, "tree": context["tree"], "stack_head": result.stack_head, "context": str(path)}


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
    stack: bool = False


def make_context(args) -> Context:
    repo = Path(args.repo).resolve()
    upstream = args.upstream or git("remote", "get-url", "upstream", cwd=repo).stdout.strip()
    fork_url = args.fork or git("remote", "get-url", "origin", cwd=repo).stdout.strip()
    return Context(repo, Paths(Path(args.state_dir).expanduser()), args.channel, upstream, fork_url, getattr(args, "stack", False))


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
    previous = state["blocked"] or {}
    seen = previous.get("key") or incident_key(read_text_or_empty(previous.get("report")))
    same = bool(seen) and previous.get("tag") == tag and previous.get("kind") == kind and seen == incident_key(body)
    report = write_report(ctx.paths, ctx.channel, tag, kind, body)
    state["blocked"] = {"tag": tag, "kind": kind, "fingerprint": fingerprint, "at": now(), "report": str(report), "key": incident_key(body)}
    save_state(ctx.paths, ctx.channel, state)
    if same:
        log(f"{tag}: rechecked and blocked by the same {kind} as before; not reported again")
    else:
        notify(report)
    return EX_BLOCKED


def incident_key(body: str) -> str:
    """A report without the lines that change on every look (the time, the fork main it ran on): the same problem found again is the
    same incident, so a recheck alerts only when what is wrong has changed."""
    return "\n".join(line for line in body.splitlines() if not line.startswith(("- time:", "- fork main:")))


def read_text_or_empty(path: str | None) -> str:
    try:
        return Path(path).read_text() if path else ""
    except OSError:
        return ""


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
    if result and result.rebase_detail and ctx.stack:
        lines += [f"- stack: {result.rebase_detail}", ""]
    if result and result.conflicts:
        lines += ["## Conflicted files", "", *[f"- `{name}`" for name in result.conflicts], ""]
    if gate_log:
        lines += ["## Gate output (tail)", "", "```", gate_log.strip(), "```", ""]
    if ctx.stack:
        lines += [
            "## Resolve (patch stack)",
            "",
            "The stack stopped at the commit above; nothing was published and the local stack did not move.",
            f"1. Port the conflicting feature commit onto `{tag}` as a regular commit (for a tracked upstream PR, re-cut it from the PR head).",
            "2. `fork_sync.py run --stack --port OLD=NEW ...` replaces the old commit with the port and keeps the exact upstream base.",
            "3. Or pass `--reference <tree-ish>`: a tree a person resolved (for example a hand-merged branch); the stack must then land on exactly that tree.",
            "",
        ]
        return "\n".join(lines)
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
    if getattr(args, "each", False):
        import fork_cadence  # late: it imports this module

        return fork_cadence.cadence(ctx, args)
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

            result = integrate_stack(ctx, work, fork_head, tag, tag_sha, args) if args.stack else integrate(work, fork_head, tag, tag_sha)
            log(f"{tag}: {result.kind}; {'stack' if args.stack else 'rebase rehearsal'}: {result.rebase} ({result.rebase_detail})")
            if result.kind == "conflict":
                body = conflict_report(ctx, tag, tag_sha, fork_head, result, "", "stack replay conflict" if args.stack else "merge conflict")
                return block(ctx, state, tag, "conflict", fingerprint, body, args.dry_run)
            if result.kind == "stack_error":
                body = conflict_report(ctx, tag, tag_sha, fork_head, result, "", "stack verification refused")
                return block(ctx, state, tag, "stack", fingerprint, body, args.dry_run)
            assert result.commit
            if not args.no_gate:
                ok, tail = run_gate(work, result.commit, tag_sha)
                if not ok and result.pr_applied:
                    # The tracked PR's new commits ride in this candidate. Do not let them hold the upstream sync back:
                    # report them once and retry the sync without them.
                    import fork_pr

                    log(f"gate failed with {len(result.pr_applied)} tracked PR commit(s) applied; retrying without them")
                    fork_pr.report_review(ctx.paths, args.track_pr, args.pr_slug or fork_pr.slug_of(ctx.upstream), result.pr_plan["head"], tag_sha,
                                          "gate-failed-with-pr", "the gate failed on the candidate with the PR's new commits applied; "
                                          "the sync went ahead without them. Gate output (tail):\n" + tail[-800:], result.pr_applied[:10], args.dry_run)
                    retry_result = integrate_stack(ctx, work, fork_head, tag, tag_sha, args, with_pr_port=False)
                    if retry_result.kind == "merged":
                        result = retry_result
                        ok, tail = run_gate(work, result.commit, tag_sha)
                if not ok:
                    body = conflict_report(ctx, tag, tag_sha, fork_head, result, tail, "gate failed")
                    return block(ctx, state, tag, "gate", fingerprint, body, args.dry_run)

            candidate_ref = f"refs/heads/sync/{ctx.channel}/{tag}"
            rebased_ref = f"refs/heads/sync-rebased/{ctx.channel}/{tag}"
            if args.dry_run:
                print(json.dumps({"tag": tag, "candidate": result.commit, "rebase": result.rebase, "pr_tracking": result.pr_plan,
                                  "pr_port": {"applied": result.pr_applied or [], "stack_head": result.stack_head}}, indent=2))
                return EX_OK
            if args.push:
                push_new_ref(work, result.commit, candidate_ref)
                if result.rebase == "equivalent" and result.rebase_commit:
                    push_new_ref(work, result.rebase_commit, rebased_ref)
            kept = {}
            if result.stack_head:
                # local, never-pushed refs: the advanced stack and the main it absorbed
                fork_stack.store_refs(ctx.repo, work, result.stack_head, fork_head)
                kept = store_candidate(ctx, work, tag, tag_sha, fork_head, result, args)
            superseded(state, tags, tag, "published" if args.push else "verified", tag_sha, fork_head, result)
            state["handled"][tag].update(kept)
            state["handled"][tag]["candidate_ref"] = candidate_ref if args.push else None
            state["blocked"] = None
            save_state(ctx.paths, ctx.channel, state)
            if args.track_pr and result.pr_plan and (result.pr_plan["action"] != "port-incremental" or result.pr_applied):
                import fork_pr

                fork_pr.mark_checked(ctx.paths, args.track_pr, result.pr_plan)  # only now: errors never move it
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

        return build_and_record(ctx, state, tag) if args.build else EX_OK


def feed_source_path() -> Path:
    return Path(os.environ.get("T3_FORK_SYNC_FEED_SOURCE") or Path.home() / ".local/share/t3-personal/feed/source.txt")


def pinned_problem(ctx: "Context", entry: dict) -> tuple[str | None, str | None]:
    """After a build of a candidate: does the feed's signed source.txt name exactly that candidate's source? (problem, version)"""
    import release_source

    path = feed_source_path()
    if not path.exists():
        return f"the feed has no source.txt after the build ({path})", None
    try:
        pinned = release_source.parse_source(path.read_text())
    except release_source.PinError as error:
        return str(error), None
    fork = git("rev-list", "--parents", "-n", "1", entry["candidate"], cwd=ctx.repo).stdout.split()[1]
    for name, expected in (("upstream", entry["sha"]), ("tree", entry["tree"]), ("fork", fork)):
        if pinned[name] != expected:
            return f"the built source pins {name} {pinned[name][:12]} but the candidate is {expected[:12]}", None
    return None, pinned["version"]


def build_and_record(ctx: Context, state: dict, tag: str, backoff: bool = False) -> int:
    """Hand the tag to the release build once. A failure is recorded (attempts, error, when to try again) and reported on
    the first attempt and every third after; success requires the build to have pinned exactly the candidate."""
    entry = state["handled"][tag]
    code = start_build(ctx, tag, entry)
    problem, version = (None, None)
    if code == 0 and entry.get("candidate") and entry.get("context"):
        problem, version = pinned_problem(ctx, entry)
    if code == 0 and not problem:
        entry.update(built=True, attempts=0, retry_after=0, last_error=None)
        if version:
            entry["version"] = version
        save_state(ctx.paths, ctx.channel, state)
        # After the state is saved, so a kill here cannot send it twice: a release is recorded as built once.
        body = (f"# Release built: {tag}\n\n- channel: `{ctx.channel}`\n- version: `{entry.get('version', 'unknown')}`\n"
                f"- upstream: `{entry['sha']}`\n- tree: `{entry.get('tree', 'unknown')}`\n"
                f"- candidate: `{entry.get('candidate', 'none')}` (local, never pushed)\n- time: {now()}\n\n"
                "The build pinned exactly this source and the private feed has it. Release notes are in the feed's signed payload.\n")
        notify(write_report(ctx.paths, ctx.channel, tag, "built", body))
        return 0
    entry["attempts"] = entry.get("attempts", 0) + 1
    entry["last_error"] = problem or f"build exited {code}"
    if backoff:
        entry["retry_after"] = time.time() + min(900 * 2 ** (entry["attempts"] - 1), 21600)
    save_state(ctx.paths, ctx.channel, state)
    log(f"{tag}: {entry['last_error']}; the next run will retry it (attempt {entry['attempts']})")
    if entry["attempts"] == 1 or entry["attempts"] % 3 == 0:
        body = (f"# Release build failed: {tag}\n\n- channel: `{ctx.channel}`\n- attempt: {entry['attempts']}\n- error: {entry['last_error']}\n"
                f"- candidate: `{entry.get('candidate', 'none')}` (local, never pushed)\n- time: {now()}\n\n"
                "Nothing was published for this tag and no later nightly will be built until it succeeds. "
                "The next run retries it" + (" after a backoff." if backoff else ".") + "\n")
        notify(write_report(ctx.paths, ctx.channel, tag, "build", body))
    return code or 1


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


def start_build(ctx: Context, tag: str, entry: dict | None = None) -> int:
    script = Path(os.environ.get("T3_FORK_SYNC_BUILD_SCRIPT") or ctx.repo / "scripts/personal-release/nightly.sh")
    env = {**os.environ, "T3_PERSONAL_UPSTREAM_TAG": tag}
    if entry and entry.get("candidate") and entry.get("context"):
        # The verified candidate, local and never pushed: the build must not merge the tag into main itself.
        env["T3_PERSONAL_CANDIDATE"] = entry["candidate"]
        env["T3_PERSONAL_RELEASE_CONTEXT"] = entry["context"]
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
    parser.add_argument("--each", action="store_true", help="--stack: handle EVERY published tag in order (durable catch-up), one build per tag, never pushing; see fork_cadence.py")
    parser.add_argument("--max-per-run", type=int, default=3, help="--each: at most this many tags per run; the rest wait for the next tick")
    parser.add_argument("--baseline", help="--each: the newest tag already covered; later tags are the ones to build (default: the newest tag main contains)")
    parser.add_argument("--stack", action="store_true", help="integrate through the local patch stack (fork_stack.py) instead of a plain merge")
    parser.add_argument("--port", action="append", help="--stack: OLD=NEW, replace a conflicting stack commit with its port")
    parser.add_argument("--track-pr", type=int, help="--stack: also follow this upstream PR (see fork_pr.py): retires a verified-merged port, reports reviews once")
    parser.add_argument("--pr-port", action="store_true", help="--track-pr: apply the PR's clean new commits on top of the stack, so the candidate and its gate contain them")
    parser.add_argument("--pr-slug", help="owner/repo the trailers and config are keyed by (default: from the upstream URL)")
    parser.add_argument("--pr-config", help="tracked exclusions and legacy ports (default: tracked-prs.json beside fork_pr.py)")
    parser.add_argument("--pr-info", help="JSON file standing in for GitHub PR state (offline/tests)")
    parser.add_argument("--pr-seed-from", help="legacy port without trailers: the stack commit")
    parser.add_argument("--pr-ported-head", help="the PR commit the legacy port was cut from")
    parser.add_argument("--pr-scope", action="append", help="extra path glob an updated port may touch")
    parser.add_argument("--reference", help="--stack: a tree-ish a person resolved; the stack must land on exactly that tree")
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
