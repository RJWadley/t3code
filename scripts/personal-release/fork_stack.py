#!/usr/bin/env python3
"""Keep the fork's own commits as one linear patch stack on top of an upstream commit.

    fork_stack.py build   --base <upstream-commit> --tip <merged-rev>     one-time: linearize history
    fork_stack.py advance --onto <upstream-rev> [--main <rev>] [--reference <tree-ish>] [--port OLD=NEW]
    fork_stack.py join    --main <rev> --target <upstream-rev>            fast-forwardable commit for main
    fork_stack.py status

Everything is local. The stack lives in `refs/stack/personal` (outside refs/heads and refs/tags, so
no default push or fetch spec ever publishes it) with a reflog. Replay happens in a scratch clone;
the source repository only receives the finished ref. Nothing is pushed and no branch is touched.

Why a reference tree: replaying commit by commit re-conflicts on every place an earlier upstream merge
was resolved by hand. The tree that merge produced is the known answer, so a conflicted path is
resolved from the reference and the whole stack must then land on EXACTLY that tree. A stack whose final
tree differs from the reference is refused (or, with --reconcile, closed by one visible commit).

`join` is how a verified stack reaches public main without rewriting it and without publishing the stack:
a commit whose tree is the stack tip's tree and whose parents are (previous main, the exact upstream target).
It is an ordinary upstream merge as far as public history can tell, a plain fast-forward of main that adds
no ref. The stack's own commits are never parents, so their ids never become public ancestors (make_join
fails closed if anything but the join itself would be new). The next `advance --main` replays commits that
landed on main after the last sync at the top of the stack, so nothing a person pushed is lost.

A commit upstream has since adopted in its own form is retired with `--port OLD=drop`.
A conflicting commit can be replaced by its port, a regular feature commit written against the new upstream
(`--port OLD=NEW`). The stack keeps the exact upstream base and simply carries the port from then on.
With a port there is no merge to equal, so the result is verified against the merge of main and the target:
it may differ from it only in the paths that merge reports as conflicted.

Replays are deterministic: each replayed commit keeps its author, author date, message and original
committer identity/date, so the same inputs always give the same commit ids.

Exit codes: 0 ok, 2 usage, 6 replay conflict with no reference (clone left clean), 7 final tree differs
from the reference, 1 other failure.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

EX_ERROR, EX_USAGE, EX_CONFLICT, EX_DIVERGED = 1, 2, 6, 7
NO_SIGNING = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "commit.gpgsign", "GIT_CONFIG_VALUE_0": "false"}
STACK_REF = "refs/stack/personal"
ADAPTATION_TRAILER = "Fork-Adaptation-For"
SYNCED_REF = "refs/stack/synced"  # the main commit the stack is known to be equivalent to


class StackError(Exception):
    files: list[str] = []

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def log(message: str) -> None:
    print(f"fork-stack: {message}", file=sys.stderr, flush=True)


def git(*args: str, cwd: str | Path, check: bool = True, env: dict[str, str] | None = None):
    # Replays must be reproducible and must never use a signing key: a global commit.gpgsign would sign every cherry-pick.
    full = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GIT_EDITOR": "true", **NO_SIGNING, **(env or {})}
    proc = subprocess.run(["git", *args], cwd=cwd, env=full, text=True, capture_output=True)
    if check and proc.returncode != 0:
        raise StackError(EX_ERROR, f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()[-500:]}")
    return proc


def rev(repo: Path, name: str) -> str:
    return git("rev-parse", "--verify", "-q", f"{name}^{{commit}}", cwd=repo).stdout.strip()


def tree_of(repo: Path, name: str) -> str:
    return git("rev-parse", "--verify", "-q", f"{name}^{{tree}}", cwd=repo).stdout.strip()


def optional_ref(repo: Path, ref: str) -> str | None:
    proc = git("rev-parse", "--verify", "-q", ref, cwd=repo, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


# --- Replay -----------------------------------------------------------------------------------


@dataclass
class Replay:
    head: str
    outcomes: list[tuple[str, str, list[str]]] = field(default_factory=list)  # (sha, outcome, detail)
    residual: list[str] = field(default_factory=list)


def committer_env(work: Path, commit: str) -> dict[str, str]:
    name, email, date = git("log", "-1", "--format=%cn%x00%ce%x00%cI", commit, cwd=work).stdout.strip().split("\0")
    return {"GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email, "GIT_COMMITTER_DATE": date}


def touched(work: Path, commit: str) -> set[str]:
    return set(git("diff-tree", "--no-commit-id", "--name-only", "-r", "--root", commit, cwd=work).stdout.split())


def blob(work: Path, spec: str) -> bytes | None:
    proc = subprocess.run(["git", "cat-file", "blob", spec], cwd=work, capture_output=True)
    return proc.stdout if proc.returncode == 0 else None


def unlayer(work: Path, path: str, reference: str, ahead: list[str]) -> bytes | None:
    """`reference:path` with the changes of the commits in `ahead` taken back out (latest first), or None if
    any of them does not come out cleanly. Each is undone as a three-way merge: the file after the commit is
    the base, the file before it is 'theirs', the evolving content is 'ours'."""
    content = blob(work, f"{reference}:{path}")
    if content is None:
        return None
    for commit in reversed(ahead):
        after, before = blob(work, f"{commit}:{path}"), blob(work, f"{commit}^:{path}")
        if after is None or before is None:
            return None
        with tempfile.TemporaryDirectory() as tmp:
            ours, base, theirs = (Path(tmp) / name for name in ("ours", "base", "theirs"))
            ours.write_bytes(content)
            base.write_bytes(after)
            theirs.write_bytes(before)
            proc = subprocess.run(["git", "merge-file", "-p", str(ours), str(base), str(theirs)], capture_output=True)
            if proc.returncode != 0:
                return None
            content = proc.stdout
    return content


def adaptation_trailers(adapted: dict[str, str] | None, files: list[str]) -> str:
    """`Fork-Adaptation-For: owner/repo#N` for each tracked PR whose merge makes a reconciled adaptation unnecessary, so the
    tracker retires the reconcile commit together with the PR's port."""
    keys = sorted({adapted[f] for f in files if adapted and adapted.get(f)})
    return "\n\n" + "\n".join(f"{ADAPTATION_TRAILER}: {key}" for key in keys) if keys else ""


def replay(work: Path, commits: list[str], onto: str, reference: str | None, reconcile: bool = False,
           adapted: dict[str, str] | None = None) -> Replay:
    """Cherry-pick `commits` onto `onto` in order. Conflicted paths come from `reference` (a tree-ish)
    or the replay stops with EX_CONFLICT and the clone is reset."""
    git("checkout", "--quiet", "--detach", onto, cwd=work)
    out = Replay(head=onto)
    for index, commit in enumerate(commits):
        env = committer_env(work, commit)
        proc = git("cherry-pick", "--allow-empty", commit, cwd=work, check=False, env=env)
        if proc.returncode == 0:
            out.outcomes.append((commit, "ok", []))
            continue
        files = git("diff", "--name-only", "--diff-filter=U", cwd=work).stdout.split()
        if not files:  # the change is already in the base: nothing left to carry
            git("cherry-pick", "--skip", cwd=work)
            out.outcomes.append((commit, "dropped-empty", []))
            continue
        subject = git("log", "-1", "--format=%s", commit, cwd=work).stdout.strip()
        if reference is None:
            git("cherry-pick", "--abort", cwd=work, check=False)
            git("reset", "--quiet", "--hard", cwd=work, check=False)
            error = StackError(EX_CONFLICT, f"{commit[:12]} ({subject}) conflicts on {len(files)} files: {', '.join(files[:10])}")
            error.files = files
            raise error
        later = [(c, touched(work, c)) for c in commits[index + 1:]]
        bleed = []
        for path in files:
            if git("cat-file", "-e", f"{reference}:{path}", cwd=work, check=False).returncode != 0:
                git("rm", "--quiet", "-f", "--", path, cwd=work)
                continue
            git("checkout", reference, "--", path, cwd=work)
            ahead = [c for c, names in later if path in names]
            if ahead:
                # The reference holds the final file. Take back what the commits still to come add, so this
                # commit carries only its own change and those commits carry theirs.
                content = unlayer(work, path, reference, ahead)
                if content is None:
                    bleed.append(path)
                else:
                    (work / path).write_bytes(content)
        git("add", "-A", cwd=work)
        done = git("cherry-pick", "--continue", cwd=work, check=False, env=env)
        if done.returncode != 0:
            git("cherry-pick", "--skip", cwd=work, check=False)
        out.outcomes.append((commit, "resolved", files + ([f"(could not separate later commits' changes in: {', '.join(bleed)})"] if bleed else [])))
    out.head = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    if reference is not None:
        out.residual = git("diff", "--name-only", out.head, reference, cwd=work).stdout.split()
        if out.residual:
            # Paths a recorded adaptation changed cannot be replayed (their commit applies cleanly with the old calls): they, and
            # only they, may be closed by the visible reconcile commit without asking for --reconcile.
            reconcile = reconcile or set(out.residual) <= set(adapted or {})
            if not reconcile:
                raise StackError(EX_DIVERGED, f"stack tree differs from the reference in {len(out.residual)} files: {', '.join(out.residual[:10])}")
            tree = tree_of(work, reference)
            out.head = git("commit-tree", tree, "-p", out.head, "-m",
                           "chore(fork): reconcile the patch stack with its reference tree\n\nFiles: " + ", ".join(out.residual) + adaptation_trailers(adapted, out.residual),
                           cwd=work, env={"GIT_AUTHOR_NAME": "fork-stack", "GIT_AUTHOR_EMAIL": "fork-stack@localhost",
                                           "GIT_COMMITTER_NAME": "fork-stack", "GIT_COMMITTER_EMAIL": "fork-stack@localhost"}).stdout.strip()
            out.outcomes.append((out.head, "reconciled", out.residual))
    return out


def scratch_clone(repo: Path) -> tuple[Path, Path]:
    root = Path(tempfile.mkdtemp(prefix="fork-stack."))
    work = root / "src"
    git("clone", "--quiet", "--local", "--no-checkout", str(repo), str(work), cwd=root)
    # the clone only sees branches; bring over every object a revision argument may name
    git("fetch", "--quiet", "--no-tags", str(repo), "+refs/*:refs/src/*", cwd=work, check=False)
    return root, work


def publish(repo: Path, work: Path, commit: str, ref: str, replace: bool) -> None:
    git("fetch", "--quiet", "--no-tags", str(work), commit, cwd=repo)
    current = optional_ref(repo, ref)
    if current == commit:
        return
    if current and not replace:
        raise StackError(EX_USAGE, f"{ref} already exists at {current[:12]}; pass --replace to move it (local only, reflog keeps the old value)")
    git("update-ref", "--create-reflog", "-m", "fork-stack", ref, commit, *([current] if current else [""]), cwd=repo)


def report(result: Replay, base: str) -> None:
    for commit, outcome, detail in result.outcomes:
        if outcome != "ok":
            log(f"{commit[:11]} {outcome}" + (f": {'; '.join(detail)}" if detail else ""))
    ok = sum(1 for _, outcome, _ in result.outcomes if outcome == "ok")
    log(f"{len(result.outcomes)} commits: {ok} clean, {len(result.outcomes) - ok} otherwise; head {result.head[:12]} on {base[:12]}")


# --- Planning: shared by the CLI and fork_sync.py ---------------------------------------------

BOT = {"GIT_AUTHOR_NAME": "fork-stack", "GIT_AUTHOR_EMAIL": "fork-stack@localhost",
       "GIT_COMMITTER_NAME": "fork-stack", "GIT_COMMITTER_EMAIL": "fork-stack@localhost"}
MAX_ABSORB = 50
DROP = "drop"


@dataclass
class Advance:
    result: Replay
    base: str
    mode: str  # exact (tree equals a reference) | partial (equals the merge outside its conflicted paths) | unverified
    reference: str | None
    conflicted: list[str]
    absorbed: list[str]


def pending_user_commits(work: Path, synced: str, main: str, exclude: list[str]) -> list[str]:
    """Commits people put on main after `synced` that the stack does not carry yet.

    Upstream history that came in through merges is excluded (`exclude` = the upstream bases), and so are
    the bot's own join commits."""
    out = git("log", "--reverse", "--topo-order", "--no-merges", "--format=%H%x00%ae", f"{synced}..{main}",
              *[f"^{e}" for e in exclude], cwd=work).stdout.splitlines()
    return [line.split("\0")[0] for line in out if line.split("\0")[1] != BOT["GIT_AUTHOR_EMAIL"]]


def merge_reference(work: Path, main: str, onto: str) -> tuple[str, list[str], bool]:
    """(tree, conflicted paths, clean) of merging `onto` into `main`; the tree of a conflicted merge holds markers."""
    proc = git("merge-tree", "--write-tree", "--name-only", "--no-messages", main, onto, cwd=work, check=False)
    lines = proc.stdout.splitlines()
    if proc.returncode not in (0, 1) or not lines:
        raise StackError(EX_ERROR, f"git merge-tree failed: {proc.stderr.strip()[-300:]}")
    return lines[0], [line for line in lines[1:] if line], proc.returncode == 0


def stacked_reference(work: Path, stack: str, synced: str, main: str, onto: str) -> tuple[str, list[str], bool]:
    """The tree a correct advance must produce: the stack merged with the new base, plus whatever people put on main
    since the last sync. Using the stack (not main) as the starting point matters once the stack is ahead of main
    with commits that only exist in an unpromoted candidate; for a stack equal to main it is the same tree."""
    tree, conflicted, clean = merge_reference(work, stack, onto)
    synced = equivalent_synced(work, stack, synced, main) if main != synced else synced
    if main == synced:
        return tree, conflicted, clean
    ours = git("commit-tree", tree, "-p", stack, "-m", "reference", cwd=work, env=BOT).stdout.strip()
    proc = git("merge-tree", "--write-tree", "--name-only", "--no-messages", f"--merge-base={synced}", ours, main, cwd=work, check=False)
    lines = proc.stdout.splitlines()
    if proc.returncode not in (0, 1) or not lines:
        raise StackError(EX_ERROR, f"git merge-tree failed: {proc.stderr.strip()[-300:]}")
    return lines[0], sorted(set(conflicted) | {line for line in lines[1:] if line}), clean and proc.returncode == 0


def apply_ports(work: Path, commits: list[str], ports: dict[str, str]) -> list[str]:
    """Swap a stack commit for its port: a regular feature commit written against the new upstream.

    The port replaces the old commit for good (the new stack carries only the port); the upstream base does
    not move to wherever the port was written."""
    swapped: list[str | None] = list(commits)
    for old, new in ports.items():
        if old not in swapped:
            raise StackError(EX_USAGE, f"--port: {old[:12]} is not a commit of the stack")
        if new == DROP:  # upstream now carries this feature in its own form
            swapped[swapped.index(old)] = None
            continue
        if len(git("rev-list", "--parents", "-1", new, cwd=work).stdout.split()) != 2:
            raise StackError(EX_USAGE, f"--port: {new[:12]} must be a single, non-merge commit")
        swapped[swapped.index(old)] = new
    return [c for c in swapped if c]


def equivalent_synced(work: Path, stack: str, synced: str, main: str) -> str:
    """The newest commit of `synced..main` whose tree IS the stack's tree, else `synced`.

    `synced` is "the main commit the stack is equivalent to". When a person integrates a verified candidate into main by hand
    (a merge of the same upstream tag with the same content), main holds that equivalent commit while the local ref still names
    the older main. Merging main against that stale ref replays the whole upstream tag as if it were new: every file the next
    nightly touches again conflicts, in files the stack already carries. A commit with exactly the stack's tree is proof of
    equivalence by definition, so it is the better merge base; anything after it is genuinely new to the stack."""
    tree = tree_of(work, stack)
    for line in git("log", "--topo-order", "--format=%H %T", f"{synced}..{main}", cwd=work).stdout.splitlines():
        commit, _, commit_tree = line.partition(" ")
        if commit_tree == tree:
            return commit
    return synced


def plan_advance(work: Path, *, stack: str, synced: str | None, onto: str, main: str | None,
                 reference: str | None = None, reconcile: bool = False, ports: dict[str, str] | None = None,
                 adapted: dict[str, str] | None = None) -> Advance:
    base = git("merge-base", stack, onto, cwd=work).stdout.strip()
    commits = apply_ports(work, git("rev-list", "--reverse", "--topo-order", "--no-merges", f"{base}..{stack}", cwd=work).stdout.split(), ports or {})
    absorbed: list[str] = []
    if main:
        if not synced:
            raise StackError(EX_USAGE, f"{SYNCED_REF} is missing: run build first, it records the main the stack matches")
        if git("merge-base", "--is-ancestor", synced, main, cwd=work, check=False).returncode != 0:
            raise StackError(EX_ERROR, f"main no longer contains {synced[:12]}, the main the stack was last synced with; main was rewritten")
        synced = equivalent_synced(work, stack, synced, main)
        absorbed = pending_user_commits(work, synced, main, [base, onto])
        if len(absorbed) > MAX_ABSORB:
            raise StackError(EX_ERROR, f"{len(absorbed)} commits on main look new to the stack (limit {MAX_ABSORB}); upstream history merged into main by hand?")
        commits += absorbed
    exact, conflicted, mode = None, [], "unverified"
    if reference:
        exact, mode = tree_of(work, reference), "exact"
    elif main:
        tree, conflicted, clean = stacked_reference(work, stack, synced, main, onto)
        if clean:
            exact, mode = tree, "exact"
        else:
            mode, merge_tree = "partial", tree
    result = replay(work, commits, onto, exact, reconcile, adapted)
    if mode == "partial":
        stray = sorted(set(git("diff", "--name-only", result.head, merge_tree, cwd=work).stdout.split()) - set(conflicted))
        if stray:
            raise StackError(EX_DIVERGED, f"stack differs from the merge of main and the new base outside its conflicts, in {len(stray)} files: {', '.join(stray[:10])}")
    return Advance(result, base, mode, exact, conflicted, absorbed)


def make_join(work: Path, *, main: str, target: str, stack: str, message: str | None = None) -> str | None:
    """The commit that publishes a verified stack: parents (previous main, exact upstream target), tree of the stack tip.

    The stack's own commits are never parents, so their ids never become public. Returns None when there is
    nothing to publish. Deterministic: the same inputs give the same commit id."""
    if git("merge-base", "--is-ancestor", target, stack, cwd=work, check=False).returncode != 0:
        raise StackError(EX_ERROR, f"the stack is not based on {target[:12]}; advance it onto the target first")
    if git("rev-list", "--merges", "--count", f"{target}..{stack}", cwd=work).stdout.strip() != "0":
        raise StackError(EX_ERROR, "the stack contains merge commits")
    tree = tree_of(work, stack)
    parents = [main] + ([] if git("merge-base", "--is-ancestor", target, main, cwd=work, check=False).returncode == 0 else [target])
    if parents == [main] and tree == tree_of(work, main):
        return None
    when = git("log", "-1", "--format=%cI", target if len(parents) == 2 else main, cwd=work).stdout.strip()
    subject = message or (f"merge: integrate upstream {target[:12]}" if len(parents) == 2 else "feat(fork): carry the patch stack forward")
    commit = git("commit-tree", tree, *[a for p in parents for a in ("-p", p)], "-m", subject, cwd=work,
                 env={**BOT, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}).stdout.strip()
    # Fail closed: apart from the join itself nothing may be new to public history.
    new = git("rev-list", commit, f"^{main}", f"^{target}", cwd=work).stdout.split()
    if new != [commit]:
        raise StackError(EX_ERROR, f"join would publish {len(new) - 1} other commit(s); refusing")
    if git("merge-base", "--is-ancestor", main, commit, cwd=work, check=False).returncode != 0:
        raise StackError(EX_ERROR, "join is not a fast-forward of main")
    return commit


def store_refs(repo: Path, work: Path, stack_head: str, synced_main: str | None) -> None:
    """Record the stack (and the main it absorbed) in the source repository's local, never-pushed refs."""
    publish(repo, work, stack_head, STACK_REF, True)
    if synced_main:
        publish(repo, work, synced_main, SYNCED_REF, True)


def parse_ports(repo: Path, specs: list[str]) -> dict[str, str]:
    ports = {}
    for spec in specs or []:
        old, _, new = spec.partition("=")
        if not new:
            raise StackError(EX_USAGE, f"--port wants OLD=NEW, got {spec!r}")
        ports[rev(repo, old)] = DROP if new == DROP else rev(repo, new)
    return ports


# --- Commands ---------------------------------------------------------------------------------


def cmd_build(repo: Path, args) -> int:
    base, tip = rev(repo, args.base), rev(repo, args.tip)
    if git("merge-base", "--is-ancestor", base, tip, cwd=repo, check=False).returncode != 0:
        raise StackError(EX_USAGE, "--base must be an ancestor of --tip")
    root, work = scratch_clone(repo)
    try:
        commits = git("rev-list", "--reverse", "--topo-order", "--no-merges", f"{base}..{tip}", cwd=work).stdout.split()
        result = replay(work, commits, base, tree_of(work, tip), args.reconcile)
        report(result, base)
        if optional_ref(repo, STACK_REF) and not args.replace:
            raise StackError(EX_USAGE, f"{STACK_REF} already exists; pass --replace to move it (local only, reflog keeps the old value)")
        store_refs(repo, work, result.head, tip)  # synced = the main this stack is equivalent to
        log(f"{STACK_REF} -> {result.head[:12]}; tree identical to {tip[:12]}: {tree_of(repo, result.head) == tree_of(repo, tip)}")
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


def cmd_advance(repo: Path, args) -> int:
    stack = optional_ref(repo, STACK_REF)
    if not stack:
        raise StackError(EX_USAGE, f"no stack yet: run build first ({STACK_REF} is missing)")
    onto = rev(repo, args.onto)
    root, work = scratch_clone(repo)
    try:
        if git("merge-base", "--is-ancestor", onto, stack, cwd=work, check=False).returncode == 0:
            log("the stack already contains that upstream revision; nothing to do")
            return 0
        main = rev(repo, args.main) if args.main else None
        plan = plan_advance(work, stack=stack, synced=optional_ref(repo, SYNCED_REF), onto=onto, main=main,
                            reference=args.reference, reconcile=args.reconcile, ports=parse_ports(repo, args.port))
        if plan.absorbed:
            log(f"absorbed {len(plan.absorbed)} commit(s) that landed on main since the last sync")
        log(f"verification: {plan.mode}" + (f" (all but {len(plan.conflicted)} conflicted paths)" if plan.mode == "partial" else ""))
        report(plan.result, onto)
        if args.dry_run:
            log("dry run: stack ref not moved")
            return 0
        store_refs(repo, work, plan.result.head, main)
        log(f"{STACK_REF} -> {plan.result.head[:12]}")
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


def cmd_join(repo: Path, args) -> int:
    stack, main, target = optional_ref(repo, STACK_REF), rev(repo, args.main), rev(repo, args.target)
    if not stack:
        raise StackError(EX_USAGE, "no stack to join")
    synced = optional_ref(repo, SYNCED_REF)
    root, work = scratch_clone(repo)
    try:
        # a join must lose nothing: refuse while main has commits the stack has not absorbed
        pending = pending_user_commits(work, synced, main, [target]) if synced else ["?"]
        if pending:
            raise StackError(EX_ERROR, f"main has {len(pending)} commit(s) the stack has not absorbed; run advance --main {args.main} first")
        commit = make_join(work, main=main, target=target, stack=stack, message=args.message)
        if commit is None:
            log("main already has this content; nothing to publish")
            return 0
        git("fetch", "--quiet", "--no-tags", str(work), commit, cwd=repo)  # object only: no ref, nothing public
        print(commit)
        log(f"join {commit[:12]}: parents main {main[:12]} + upstream {target[:12]}; fast-forward main with: git merge --ff-only {commit[:12]}")
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


def cmd_status(repo: Path, _args) -> int:
    for ref in (STACK_REF, SYNCED_REF):
        print(f"{ref} {optional_ref(repo, ref) or '-'}")
    return 0


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["build", "advance", "join", "status"])
    parser.add_argument("--repo", default=str(Path.home() / "Projects/t3code-personal"))
    parser.add_argument("--base")
    parser.add_argument("--tip")
    parser.add_argument("--onto")
    parser.add_argument("--main")
    parser.add_argument("--target", help="join: the exact upstream commit the stack is based on")
    parser.add_argument("--reference")
    parser.add_argument("--port", action="append", help="OLD=NEW: replace a stack commit with its port (a regular feature commit)")
    parser.add_argument("--message")
    parser.add_argument("--replace", action="store_true", help="build: move an existing local stack ref")
    parser.add_argument("--reconcile", action="store_true", help="close a tree difference with one visible commit instead of failing")
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    try:
        need = {"build": ("base", "tip"), "advance": ("onto",), "join": ("main", "target"), "status": ()}[args.command]
        for name in need:
            if not getattr(args, name):
                raise StackError(EX_USAGE, f"{args.command} needs --{name}")
        return {"build": cmd_build, "advance": cmd_advance, "join": cmd_join, "status": cmd_status}[args.command](Path(args.repo).resolve(), args)
    except StackError as error:
        log(str(error))
        return error.code


if __name__ == "__main__":
    sys.exit(main())
