#!/usr/bin/env python3
"""Follow one upstream pull request that the fork carries as a feature commit until upstream merges it.

    fork_pr.py plan   --pr 67294 [--onto <rev>] [--seed-from <stack-commit>] [--ported-head <sha>] [--scope <glob>]
    fork_pr.py track  --pr 67294 [...]        the same plan, gated by cadence, remembered, reported once
    fork_pr.py record --pr 67294 --head <sha> [--commit <sha> ...] [--stack-subject '<subject>']   note by hand what was ported
    fork_pr.py trailers --pr 67294 --head <sha> [--commit <sha> ...]  the trailer block a port commit carries

This tool only SELECTS the source for a port; it never makes one and never publishes. Someone (or another
tool) cuts the port commit and gives it the trailers below; the stack then carries it as a regular feature
commit (`fork_sync.py run --stack --port OLD=NEW`).

What is already ported is read, in this order of trust, from
  1. trailers on commits of the local stack:  Upstream-PR: <slug>#<n>, Upstream-PR-Head: <sha>,
     Upstream-PR-Commit: <sha> (one per PR commit the port contains);
  2. the local ledger written by `record` (state dir, pr-<n>.json);
  3. nothing: then, if the stack already holds commits that touch files only the PR adds, the plan stops
     for review (a legacy port without trailers) unless --seed-from names that stack commit.

Plan actions (exit 0): noop (already ported, or nothing but merges and duplicates new), port-full,
port-incremental (exactly the PR commits not yet ported, duplicates and upstream-adopted ones skipped),
drop (merged upstream and verified, with the stack commits to retire), wait (merged upstream but not yet in
the sync target). `review` (exit 5) stops before any source is chosen and says why: conflicts with the
current stack, commits outside the files the port already covers, ambiguous or rewritten ancestry, an
unverifiable merge, a PR closed without merging.

Cadence: `track` does one cheap ls-remote of the PR head and runs the full plan only when the head moved or
the interval elapsed. Interval: --min-interval, else T3_FORK_SYNC_PR_INTERVAL, else 3600 seconds.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import fork_stack
import fork_sync
from fork_sync import EX_BLOCKED, EX_ERROR, EX_OK, EX_USAGE, SyncError, git, now, retry

LEDGER_VERSION = 1
DEFAULT_INTERVAL = 3600
TRAILER_PR, TRAILER_HEAD, TRAILER_COMMIT = "Upstream-PR", "Upstream-PR-Head", "Upstream-PR-Commit"
SHA = re.compile(r"^[0-9a-f]{40}$")


# --- Inputs ------------------------------------------------------------------------------------


@dataclass
class PrInfo:
    state: str  # OPEN | MERGED | CLOSED
    merge_commit: str | None = None


def slug_of(upstream: str) -> str:
    match = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?/?$", upstream)
    return match.group(1) if match else "upstream"


def pr_info(upstream: str, number: int, info_file: str | None) -> PrInfo:
    """State of the PR. `--pr-info`/T3_FORK_SYNC_PR_INFO (a JSON file) stands in for GitHub offline and in tests."""
    path = info_file or os.environ.get("T3_FORK_SYNC_PR_INFO")
    if path:
        try:
            data = json.loads(Path(path).read_text())
            return PrInfo(data["state"].upper(), data.get("merge_commit"))
        except (OSError, ValueError, KeyError, AttributeError) as error:
            raise SyncError(EX_ERROR, f"cannot read the PR state file {path}: {error}") from error
    proc = subprocess.run(["gh", "pr", "view", str(number), "--repo", slug_of(upstream), "--json", "state,mergeCommit"],
                          text=True, capture_output=True)
    if proc.returncode != 0:
        raise SyncError(EX_ERROR, f"cannot read PR #{number}: {proc.stderr.strip()[-300:]}")
    data = json.loads(proc.stdout)
    return PrInfo(data["state"], (data.get("mergeCommit") or {}).get("oid"))


def remote_pr_head(upstream: str, number: int) -> str:
    out = retry(lambda: git("ls-remote", upstream, f"refs/pull/{number}/head").stdout)
    sha = out.split("\t")[0].strip()
    if not SHA.match(sha):
        raise SyncError(EX_ERROR, f"{upstream} has no refs/pull/{number}/head")
    return sha


# --- Ledger ------------------------------------------------------------------------------------


@dataclass
class Ported:
    heads: list[str] = field(default_factory=list)
    commits: set[str] = field(default_factory=set)
    stack_commits: list[str] = field(default_factory=list)  # stack commits that carry the PR (to retire on a merge)
    sources: list[str] = field(default_factory=list)


def ledger_path(paths: "fork_sync.Paths", number: int) -> Path:
    return paths.root / f"pr-{number}.json"


def load_ledger(paths, number: int) -> dict:
    try:
        data = json.loads(ledger_path(paths, number).read_text())
    except FileNotFoundError:
        return {"version": LEDGER_VERSION, "pr": number, "ported": [], "last_checked_at": 0, "last_head": None,
                "last_action": None, "blocked": None}
    if data.get("version") != LEDGER_VERSION or data.get("pr") != number:
        raise SyncError(EX_ERROR, f"{ledger_path(paths, number)} has an unexpected shape; refusing to guess")
    return data


def save_ledger(paths, number: int, data: dict) -> None:
    paths.root.mkdir(parents=True, exist_ok=True)
    target = ledger_path(paths, number)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, target)


def trailer_block(slug: str, number: int, head: str, commits: list[str]) -> str:
    return "\n".join([f"{TRAILER_PR}: {slug}#{number}", f"{TRAILER_HEAD}: {head}", *[f"{TRAILER_COMMIT}: {c}" for c in commits]])


def read_stack_trailers(work: Path, stack: str | None, exclude: list[str], key: str) -> Ported:
    out = Ported()
    if not stack:
        return out
    log = git("log", "--format=%H%x1f%B%x1e", stack, *[f"^{e}" for e in exclude], cwd=work).stdout
    for record in log.split("\x1e"):
        if "\x1f" not in record:
            continue
        sha, body = record.strip().split("\x1f", 1)
        lines = body.splitlines()
        if f"{TRAILER_PR}: {key}" not in [line.strip() for line in lines]:
            continue
        out.stack_commits.append(sha)
        out.sources.append(f"stack trailer on {sha[:11]}")
        for line in lines:
            match = re.match(rf"^({TRAILER_HEAD}|{TRAILER_COMMIT}):\s*([0-9a-f]{{40}})\s*$", line.strip())
            if match:
                if match.group(1) == TRAILER_HEAD:
                    out.heads.append(match.group(2))
                out.commits.add(match.group(2))
    out.stack_commits.reverse()
    return out


def merge_ledger(ported: Ported, ledger: dict, work: Path | None = None, stack_only: list[str] | None = None) -> Ported:
    for entry in ledger["ported"]:
        subject = entry.get("stack_subject")
        if subject and work is not None:
            found = [c for c in stack_only or [] if git("log", "-1", "--format=%s", c, cwd=work).stdout.strip() == subject]
            if len(found) != 1:
                raise Review("ambiguous-ancestry", f"the ledger names the stack commit {subject!r}, which matches {len(found)} stack commits")
            if found[0] not in ported.stack_commits:
                ported.stack_commits.append(found[0])
                ported.sources.append(f"ledger subject {subject!r} -> {found[0][:11]}")
        if entry["head"] not in ported.heads:
            ported.heads.append(entry["head"])
        ported.commits.update(entry["commits"])
        ported.commits.add(entry["head"])
        ported.sources.append(f"ledger entry {entry['head'][:11]}" + (f" ({entry['note']})" if entry.get("note") else ""))
    ported.heads = list(dict.fromkeys(ported.heads))
    return ported


# --- Plan --------------------------------------------------------------------------------------


@dataclass
class Plan:
    pr: int
    state: str
    action: str
    reason: str
    head: str
    onto: str
    review: list[dict] = field(default_factory=list)
    source: dict = field(default_factory=dict)
    ported: dict = field(default_factory=dict)
    drop: list[str] = field(default_factory=list)
    trailers: str = ""

    def fingerprint(self) -> str:
        raw = json.dumps([self.head, self.onto, self.action, [(r["kind"], r.get("files", [])) for r in self.review]], sort_keys=True)
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def as_json(self) -> dict:
        return {k: getattr(self, k) for k in ("pr", "state", "action", "reason", "head", "onto", "review", "source", "ported", "drop", "trailers")}


class Review(Exception):
    def __init__(self, kind: str, detail: str, files: list[str] | None = None, **extra):
        super().__init__(detail)
        self.item = {"kind": kind, "detail": detail, **({"files": files} if files else {}), **extra}


_patch_cache: dict[tuple[str, str], str] = {}


def patch_id(work: Path, commit: str) -> str | None:
    key = (str(work), commit)
    if key not in _patch_cache:
        shown = subprocess.run(["git", "show", "--format=", "--no-color", commit], cwd=work, capture_output=True, text=True)
        ident = subprocess.run(["git", "patch-id", "--stable"], cwd=work, input=shown.stdout, capture_output=True, text=True).stdout.split()
        _patch_cache[key] = ident[0] if shown.returncode == 0 and ident else ""
    return _patch_cache[key] or None


def has_object(work: Path, sha: str) -> bool:
    return git("cat-file", "-e", f"{sha}^{{commit}}", cwd=work, check=False).returncode == 0


def is_ancestor(work: Path, old: str, new: str) -> bool:
    return git("merge-base", "--is-ancestor", old, new, cwd=work, check=False).returncode == 0


def pr_commits(work: Path, head: str, excludes: list[str]) -> list[str]:
    return git("rev-list", "--reverse", "--topo-order", "--no-merges", head, *[f"^{e}" for e in excludes], cwd=work).stdout.split()


def touched(work: Path, commit: str) -> list[str]:
    return git("diff-tree", "--no-commit-id", "--name-only", "-r", "--root", commit, cwd=work).stdout.split()


def scope_dirs(files: list[str]) -> set[str]:
    return {os.path.dirname(f) for f in files if os.path.dirname(f)}


def in_scope(path: str, dirs: set[str], globs: list[str]) -> bool:
    return any(path.startswith(d + "/") for d in dirs) or any(fnmatch.fnmatch(path, g) for g in globs)


def infer_snapshot(work: Path, seed: str, candidates: list[str]) -> str:
    """Which PR commit a legacy port (no trailers) was cut from: the one whose files equal the port's most often.

    Every file the port ADDED must match exactly (those are the PR's own files). A unique best score is the answer;
    a tie, or nothing matching, is ambiguous and goes to review with the evidence."""
    files = git("diff", "--name-only", f"{seed}^", seed, cwd=work).stdout.split()
    added = [line.split("\t")[1] for line in git("diff", "--name-status", "--no-renames", f"{seed}^", seed, cwd=work).stdout.splitlines() if line.startswith("A")]
    wanted = {f: git("rev-parse", f"{seed}:{f}", cwd=work).stdout.strip() for f in files}
    scored = []
    for commit in candidates:
        blob = lambda f: git("rev-parse", "-q", "--verify", f"{commit}:{f}", cwd=work, check=False).stdout.strip()
        if all(blob(f) == wanted[f] for f in added):
            scored.append((sum(1 for f in files if blob(f) == wanted[f]), commit))
    if not scored:
        raise Review("ambiguous-ancestry", f"no PR commit matches the files {seed[:11]} added; it was not cut from this PR's history")
    best = max(score for score, _ in scored)
    top = [c for score, c in scored if score == best]
    if len(top) > 1:
        raise Review("ambiguous-ancestry",
                     f"legacy port {seed[:11]} matches {len(top)} PR commits equally well ({best}/{len(files)} files); "
                     "name the right one with --ported-head",
                     candidates=[{"commit": c, "files_equal": best, "of": len(files)} for c in top])
    return top[0]


def adopted_upstream(work: Path, commit: str, onto: str, limit: int = 400) -> bool:
    """Has upstream already taken this commit's patch under another id?

    `git cherry` cannot say once the PR branch has merged upstream in (the merge base is then upstream's tip), so
    compare patch ids with the upstream commits since this commit's own fork point that touch the same files."""
    parent = git("rev-parse", "-q", "--verify", f"{commit}^", cwd=work, check=False).stdout.strip()
    base = git("merge-base", parent, onto, cwd=work, check=False).stdout.strip() if parent else ""
    wanted = patch_id(work, commit)
    if not base or not wanted:
        return False
    names = touched(work, commit)
    candidates = git("log", "--no-merges", f"--max-count={limit}", "--format=%H", f"{base}..{onto}", "--", *names, cwd=work).stdout.split()
    return any(patch_id(work, c) == wanted for c in candidates)


def probe_sequence(work: Path, ours: str, commits: list[str]) -> tuple[str, list[str]] | None:
    """Apply the PR's own new commits, one after another, to `ours` without touching any checkout.

    Returns (the first commit that conflicts, its conflicted files), or None when all apply. This is what a port
    does, so upstream changes the PR branch merely merged in are not mistaken for PR changes."""
    current = ours
    for commit in commits:
        proc = git("merge-tree", "--write-tree", "--name-only", "--no-messages", f"--merge-base={commit}^", current, commit, cwd=work, check=False)
        lines = proc.stdout.splitlines()
        if proc.returncode == 1:
            return commit, [line for line in lines[1:] if line]
        if proc.returncode != 0:
            raise SyncError(EX_ERROR, f"git merge-tree failed: {proc.stderr.strip()[-300:]}")
        current = git("commit-tree", lines[0], "-p", current, "-m", "probe", cwd=work, env=fork_sync.IDENTITY).stdout.strip()
    return None


def verify_inclusion(work: Path, head: str, merge_commit: str) -> str:
    """How we know upstream's merge carries the PR as it stands (raises Review when it cannot be shown)."""
    if is_ancestor(work, head, merge_commit):
        return "the PR head is an ancestor of the upstream merge"
    base = git("merge-base", head, f"{merge_commit}^", cwd=work, check=False).stdout.strip()
    if not base:
        raise Review("content-mismatch", "cannot relate the PR head to upstream's merge commit")
    pr_patch = subprocess.run(f"git diff {base} {head} | git patch-id --stable", shell=True, cwd=work, capture_output=True, text=True).stdout.split()
    up_patch = subprocess.run(f"git diff {merge_commit}^ {merge_commit} | git patch-id --stable", shell=True, cwd=work, capture_output=True, text=True).stdout.split()
    if pr_patch and up_patch and pr_patch[0] == up_patch[0]:
        return "upstream's squash has the same patch as the PR"
    paths = git("diff", "--name-only", base, head, cwd=work).stdout.split()
    differing = [p for p in paths if git("rev-parse", "-q", "--verify", f"{merge_commit}:{p}", cwd=work, check=False).stdout !=
                 git("rev-parse", "-q", "--verify", f"{head}:{p}", cwd=work, check=False).stdout]
    if not differing:
        return f"all {len(paths)} files the PR changes are identical in upstream's merge"
    raise Review("content-mismatch", f"upstream's merge differs from the PR head in {len(differing)} of {len(paths)} files; check what maintainers changed",
                 differing[:20])


def build_plan(work: Path, *, number: int, slug: str, info: PrInfo, head: str, onto: str, main: str | None,
               upstream_main: str, stack: str | None, ledger: dict, seed_from: str | None,
               ported_head: str | None, scope_globs: list[str]) -> Plan:
    key = f"{slug}#{number}"
    plan = Plan(number, info.state, "review", "", head, onto)
    excludes = [onto, upstream_main]
    try:
        stack_only = [] if not stack else git("rev-list", stack, f"^{onto}", f"^{upstream_main}", cwd=work).stdout.split()
        ported = merge_ledger(read_stack_trailers(work, stack, [onto, upstream_main], key), ledger, work, stack_only)
        if ported_head:
            if not has_object(work, ported_head) or not is_ancestor(work, ported_head, head):
                raise Review("ambiguous-ancestry", f"--ported-head {ported_head[:11]} is not part of the PR's history")
            ported.heads.append(ported_head)
            ported.commits.add(ported_head)
            ported.sources.append("--ported-head")
        plan.ported = {"heads": ported.heads, "commits": len(ported.commits), "stack_commits": ported.stack_commits, "sources": ported.sources}

        if info.state == "CLOSED":
            raise Review("closed", f"PR #{number} was closed without merging; keep the port or retire it by hand")
        if info.state == "MERGED":
            return merged_plan(work, plan, info, head, onto, ported, seed_from)
        return open_plan(work, plan, number=number, slug=slug, head=head, onto=onto, stack=stack, stack_only=stack_only,
                         ported=ported, excludes=excludes, seed_from=seed_from, scope_globs=scope_globs)
    except Review as review:
        plan.action, plan.reason = "review", review.item["detail"]
        plan.review.append(review.item)
        return plan


def merged_plan(work, plan: Plan, info: PrInfo, head, onto, ported: Ported, seed_from) -> Plan:
    mc = info.merge_commit
    if not mc:
        raise Review("content-mismatch", "GitHub reports the PR merged but gave no merge commit")
    if not has_object(work, mc):
        raise Review("ambiguous-ancestry", f"upstream's merge commit {mc[:11]} is not available locally")
    if not is_ancestor(work, mc, onto):
        plan.action, plan.reason = "wait", f"merged upstream as {mc[:11]}, which the sync target {onto[:11]} does not contain yet; keep the port"
        return plan
    how = verify_inclusion(work, head, mc)
    retire = list(ported.stack_commits) or ([seed_from] if seed_from else [])
    plan.drop = retire
    plan.source = {"merge_commit": mc, "verified": how}
    if retire:
        plan.action, plan.reason = "drop", f"merged upstream as {mc[:11]} and verified ({how}); retire the port with --port OLD=drop"
    else:
        plan.action, plan.reason = "noop", f"merged upstream and verified ({how}); the stack carries no port of it"
    return plan


def open_plan(work, plan: Plan, *, number, slug, head, onto, stack, stack_only, ported: Ported, excludes, seed_from,
              scope_globs) -> Plan:
    all_commits = pr_commits(work, head, excludes)
    base_hint = git("merge-base", head, onto, cwd=work, check=False).stdout.strip() or onto
    files_of_ported: list[str] = []
    last: str | None = None
    if not ported.heads and not ported.commits:
        pr_added = set(git("diff", "--diff-filter=A", "--name-only", base_hint, head, cwd=work).stdout.split())
        overlapping = [c for c in stack_only if pr_added & set(touched(work, c))]
        if seed_from:
            last = infer_snapshot(work, seed_from, all_commits)
            files_of_ported = touched(work, seed_from)
            plan.ported["sources"].append(f"inferred from {seed_from[:11]}: {last[:11]}")
        elif overlapping:
            raise Review("legacy-overlap",
                         f"the stack already has {len(overlapping)} commit(s) touching files only this PR adds, with no trailers: "
                         "pass --seed-from <that stack commit>",
                         [c[:11] for c in overlapping[:10]])
        mode = "port-full" if not last else "port-incremental"
    else:
        order = [h for h in ported.heads if all(h == o or is_ancestor(work, o, h) for o in ported.heads if has_object(work, o))]
        if not ported.heads:
            raise Review("ambiguous-ancestry", "the ledger lists ported commits but no head to continue from")
        if not order or any(not has_object(work, h) for h in ported.heads):
            raise Review("ambiguous-ancestry", f"ported heads {', '.join(h[:11] for h in ported.heads)} are not on one line of history or are no longer available")
        last = order[-1]
        mode = "port-incremental"
        if last == head:
            plan.action, plan.reason = "noop", f"head {head[:11]} is already ported"
            plan.source = {"head": head, "commits": []}
            return plan
    skipped_upstream: list[str] = []
    skipped_dupes: list[str] = []
    if last and not is_ancestor(work, last, head):
        # force-pushed or rebased PR: every ported commit must still be there, by patch, or we do not know what is new
        known = {patch_id(work, c) for c in all_commits}
        lost = [c for c in sorted(ported.commits) if has_object(work, c) and patch_id(work, c) not in known]
        unknown = [c for c in sorted(ported.commits) if not has_object(work, c)]
        if lost or unknown:
            raise Review("ambiguous-ancestry",
                         f"the PR history was rewritten: {len(lost)} ported commit(s) have no equal patch in it and {len(unknown)} are unavailable",
                         [c[:11] for c in (lost + unknown)[:10]])
        candidates = all_commits
    elif last:
        candidates = pr_commits(work, head, excludes + [last])
    else:
        candidates = all_commits
    ported_patches = {patch_id(work, c) for c in ported.commits if has_object(work, c)} - {None}
    new = []
    for commit in candidates:
        if commit in ported.commits:
            continue
        if patch_id(work, commit) in ported_patches:
            skipped_dupes.append(commit)
        elif adopted_upstream(work, commit, onto):
            skipped_upstream.append(commit)
        else:
            new.append(commit)
    plan.source = {"head": head, "base": last or base_hint, "commits": new, "skipped_duplicates": skipped_dupes,
                   "skipped_upstream": skipped_upstream, "onto": onto}
    if not new:
        plan.action, plan.reason = "noop", f"head {head[:11]} adds nothing new to port ({len(skipped_dupes)} duplicate, {len(skipped_upstream)} already upstream)"
        return plan

    if last or scope_globs:
        # What the port already covers: the legacy port's files, the ported PR commits' files, and the stack
        # commits that carry the PR.
        covered = set(files_of_ported)
        if seed_from:
            covered |= set(touched(work, seed_from))
        for commit in ported.commits:
            if has_object(work, commit):
                covered |= set(touched(work, commit))
        for commit in ported.stack_commits:
            covered |= set(touched(work, commit))
        files_of_ported = sorted(covered)
        dirs = scope_dirs(files_of_ported)
        stray = {}
        for commit in new:
            outside = [f for f in touched(work, commit) if not in_scope(f, dirs, scope_globs)]
            if outside:
                stray[commit[:11]] = outside
        if stray:
            flat = sorted({f for fs in stray.values() for f in fs})
            raise Review("unrelated-changes",
                         f"{len(stray)} new PR commit(s) touch {len(flat)} file(s) outside the directories the port already covers; "
                         "approve them with --scope '<glob>' after reading them",
                         flat[:30], commits=sorted(stray))
    stuck = probe_sequence(work, stack or onto, new)
    if stuck:
        commit, conflicts = stuck
        raise Review("conflict", f"PR commit {commit[:11]} ({git('log', '-1', '--format=%s', commit, cwd=work).stdout.strip()[:70]}) conflicts with "
                     f"{'the current stack' if stack else 'the sync target'} in {len(conflicts)} file(s)", conflicts[:30], commits=[commit])
    plan.action = mode
    plan.reason = f"{len(new)} PR commit(s) to port onto {onto[:11]}" + (f" (continuing from {last[:11]})" if last else " (first port)")
    cumulative = sorted(ported.commits | set(new))
    plan.trailers = trailer_block(slug, number, head, cumulative)
    return plan


# --- Command plumbing --------------------------------------------------------------------------


def fetch_pr_refs(work: Path, repo: Path, number: int) -> tuple[str, str]:
    """Bring the PR head, upstream main and the local stack refs into a scratch clone that has an `upstream` remote."""
    retry(lambda: git("fetch", "--quiet", "--no-tags", "upstream", f"+refs/pull/{number}/head:refs/sync/pr/{number}",
                      "+refs/heads/main:refs/sync/upstream-main", cwd=work))
    git("fetch", "--quiet", "--no-tags", str(repo), "+refs/stack/*:refs/stack/*", cwd=work, check=False)
    return git("rev-parse", f"refs/sync/pr/{number}", cwd=work).stdout.strip(), git("rev-parse", "refs/sync/upstream-main", cwd=work).stdout.strip()


def prepare_work(repo: Path, upstream: str, number: int) -> tuple[Path, Path, str, str]:
    scratch = Path(tempfile.mkdtemp(prefix="fork-pr."))
    work = scratch / "src"
    git("clone", "--quiet", "--local", "--no-checkout", str(repo), str(work))
    git("remote", "add", "upstream", upstream, cwd=work)
    head, upstream_main = fetch_pr_refs(work, repo, number)
    return scratch, work, head, upstream_main


def plan_in_work(work: Path, repo: Path, upstream: str, paths, args, onto: str, number: int) -> Plan:
    """The plan inside an existing scratch clone (fork_sync's), for the sync target `onto`."""
    head, upstream_main = fetch_pr_refs(work, repo, number)
    stack = git("rev-parse", "-q", "--verify", fork_stack.STACK_REF, cwd=work, check=False).stdout.strip() or None
    rev = lambda name: git("rev-parse", "--verify", f"{name}^{{commit}}", cwd=work).stdout.strip() if name else None
    return build_plan(work, number=number, slug=getattr(args, "slug", None) or slug_of(upstream),
                      info=pr_info(upstream, number, args.pr_info), head=head, onto=onto, main=None,
                      upstream_main=upstream_main, stack=stack, ledger=load_ledger(paths, number),
                      seed_from=rev(args.seed_from), ported_head=rev(args.ported_head), scope_globs=args.scope or [])


def make_plan(args, ctx_repo: Path, upstream: str, paths, onto_rev: str | None = None, main: str | None = None) -> Plan:
    number = args.pr
    slug = args.slug or slug_of(upstream)
    info = pr_info(upstream, number, args.pr_info)
    scratch, work, head, upstream_main = prepare_work(ctx_repo, upstream, number)
    try:
        onto = git("rev-parse", "--verify", f"{onto_rev or args.onto}^{{commit}}", cwd=work).stdout.strip() if (onto_rev or args.onto) else upstream_main
        stack = git("rev-parse", "-q", "--verify", fork_stack.STACK_REF, cwd=work, check=False).stdout.strip() or None
        ledger = load_ledger(paths, number)
        seed = git("rev-parse", "--verify", f"{args.seed_from}^{{commit}}", cwd=work).stdout.strip() if args.seed_from else None
        ported_head = git("rev-parse", "--verify", f"{args.ported_head}^{{commit}}", cwd=work).stdout.strip() if args.ported_head else None
        return build_plan(work, number=number, slug=slug, info=info, head=head, onto=onto, main=main, upstream_main=upstream_main,
                          stack=stack, ledger=ledger, seed_from=seed, ported_head=ported_head, scope_globs=args.scope or [])
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def interval(args) -> int:
    if args.min_interval is not None:
        return args.min_interval
    return int(os.environ.get("T3_FORK_SYNC_PR_INTERVAL", DEFAULT_INTERVAL))


def report_body(plan: Plan, slug: str) -> str:
    lines = [f"# PR tracking needs review: {slug}#{plan.pr}", "", f"- PR head: `{plan.head}`", f"- sync target: `{plan.onto}`",
             f"- time: {now()}", "- nothing was ported, published or changed; the stack and existing releases are as they were", ""]
    for item in plan.review:
        lines += [f"## {item['kind']}", "", item["detail"], ""]
        for key in ("candidates", "commits"):
            if item.get(key):
                lines += [f"- {key}: " + ", ".join(f"`{c if isinstance(c, str) else c['commit'][:11]}`" for c in item[key]), ""]
        if item.get("files"):
            lines += [*[f"- `{f}`" for f in item["files"]], ""]
    return "\n".join(lines)


def report_once(paths, plan: Plan, slug: str, ledger: dict, dry_run: bool) -> None:
    if plan.action != "review":
        ledger["blocked"] = None
        return
    fingerprint = plan.fingerprint()
    if ledger["blocked"] and ledger["blocked"].get("fingerprint") == fingerprint:
        fork_sync.log(f"PR #{plan.pr}: still needs review; already reported")
        return
    if dry_run:
        return
    path = fork_sync.write_report(paths, f"pr-{plan.pr}", plan.head[:11], "review", report_body(plan, slug))
    ledger["blocked"] = {"fingerprint": fingerprint, "at": now(), "report": str(path)}
    fork_sync.notify(path)


def cmd_plan(args, track: bool) -> int:
    repo = Path(args.repo).resolve()
    upstream = args.upstream or git("remote", "get-url", "upstream", cwd=repo).stdout.strip()
    paths = fork_sync.Paths(Path(args.state_dir).expanduser())
    with fork_sync.Lock(paths.lock()) if track else _nolock():
        ledger = load_ledger(paths, args.pr)
        if track and not args.force:
            head_now = remote_pr_head(upstream, args.pr)
            age = time.time() - ledger["last_checked_at"]
            if head_now == ledger["last_head"] and age < interval(args):
                print(json.dumps({"pr": args.pr, "action": "skipped", "reason": f"head unchanged; next check in {int(interval(args) - age)}s"}))
                return EX_OK
        plan = make_plan(args, repo, upstream, paths)
        print(json.dumps(plan.as_json(), indent=2))
        if track and not args.dry_run:
            report_once(paths, plan, args.slug or slug_of(upstream), ledger, False)
            ledger.update(last_checked_at=time.time(), last_head=plan.head, last_action=plan.action)
            save_ledger(paths, args.pr, ledger)
        return EX_BLOCKED if plan.action == "review" else EX_OK


class _nolock:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def cmd_record(args) -> int:
    paths = fork_sync.Paths(Path(args.state_dir).expanduser())
    for sha in [args.head, *(args.commit or [])]:
        if not SHA.match(sha):
            raise SyncError(EX_USAGE, f"{sha!r} is not a full commit id")
    with fork_sync.Lock(paths.lock()):
        ledger = load_ledger(paths, args.pr)
        if any(e["head"] == args.head for e in ledger["ported"]):
            fork_sync.log(f"head {args.head[:11]} is already recorded")
            return EX_OK
        entry = {"head": args.head, "commits": sorted(set(args.commit or [])), "note": args.note or "", "at": now()}
        if args.stack_subject:
            entry["stack_subject"] = args.stack_subject
        ledger["ported"].append(entry)
        save_ledger(paths, args.pr, ledger)
    return EX_OK


def cmd_trailers(args) -> int:
    repo = Path(args.repo).resolve()
    upstream = args.upstream or git("remote", "get-url", "upstream", cwd=repo).stdout.strip()
    print(trailer_block(args.slug or slug_of(upstream), args.pr, args.head, sorted(set(args.commit or [args.head]))))
    return EX_OK


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["plan", "track", "record", "trailers"])
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--repo", default=str(Path.home() / "Projects/t3code-personal"))
    parser.add_argument("--upstream")
    parser.add_argument("--slug", help="owner/repo used in the trailers (default: from the upstream URL)")
    parser.add_argument("--state-dir", default=str(Path.home() / ".local/share/t3-personal/fork-sync"))
    parser.add_argument("--onto", help="the upstream revision the port is for (default: upstream main)")
    parser.add_argument("--seed-from", help="a stack commit that is a legacy port of this PR (no trailers)")
    parser.add_argument("--ported-head", help="the PR commit the legacy port was cut from, when it cannot be inferred")
    parser.add_argument("--scope", action="append", help="extra path glob the port may touch (approves unrelated-looking changes)")
    parser.add_argument("--pr-info", help="JSON file standing in for GitHub: {state, merge_commit}")
    parser.add_argument("--min-interval", type=int, help="track: seconds between full checks while the PR head is unchanged")
    parser.add_argument("--force", action="store_true", help="track: ignore the cadence")
    parser.add_argument("--dry-run", action="store_true", help="track: print the plan, remember and report nothing")
    parser.add_argument("--head")
    parser.add_argument("--commit", action="append")
    parser.add_argument("--note")
    parser.add_argument("--stack-subject", help="record: the exact subject of the stack commit that is the port (ids change on every replay)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    try:
        if args.command in ("record", "trailers") and not args.head:
            raise SyncError(EX_USAGE, f"{args.command} needs --head")
        return {"plan": lambda: cmd_plan(args, False), "track": lambda: cmd_plan(args, True),
                "record": lambda: cmd_record(args), "trailers": lambda: cmd_trailers(args)}[args.command]()
    except (SyncError, fork_stack.StackError) as error:
        fork_sync.log(str(error))
        return getattr(error, "code", EX_ERROR)


if __name__ == "__main__":
    sys.exit(main())
