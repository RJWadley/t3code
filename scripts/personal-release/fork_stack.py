#!/usr/bin/env python3
"""Keep the fork's own commits as one linear patch stack on top of an upstream commit.

    fork_stack.py build   --base <upstream-commit> --tip <merged-rev>     one-time: linearize history
    fork_stack.py advance --onto <upstream-rev> [--main <rev>] [--reference <tree-ish>]
    fork_stack.py join    --main <rev>                                    fast-forwardable commit for main
    fork_stack.py status

Everything is local. The stack lives in `refs/stack/personal` (outside refs/heads and refs/tags, so
no default push or fetch spec ever publishes it) with a reflog. Replay happens in a scratch clone;
the source repository only receives the finished ref. Nothing is pushed and no branch is touched.

Why a reference tree: replaying commit by commit re-conflicts on every place an earlier upstream merge
was resolved by hand. The tree that merge produced is the known answer, so a conflicted path is
resolved from the reference and the whole stack must then land on EXACTLY that tree. A stack whose final
tree differs from the reference is refused (or, with --reconcile, closed by one visible commit).

`join` is how a stack reaches public main without rewriting it: a commit whose tree is the stack tip's
tree and whose parents are (main, stack tip). It is a plain fast-forward of main, adds no ref, and keeps
every earlier commit reachable. The next `advance --main` picks up commits that landed on main after the
last join and replays them at the top of the stack, so nothing a person pushed is lost.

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
STACK_REF = "refs/stack/personal"
SYNCED_REF = "refs/stack/synced"  # the main commit the stack is known to be equivalent to


class StackError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def log(message: str) -> None:
    print(f"fork-stack: {message}", file=sys.stderr, flush=True)


def git(*args: str, cwd: str | Path, check: bool = True, env: dict[str, str] | None = None):
    full = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GIT_EDITOR": "true", **(env or {})}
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


def replay(work: Path, commits: list[str], onto: str, reference: str | None, reconcile: bool = False) -> Replay:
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
            raise StackError(EX_CONFLICT, f"{commit[:12]} ({subject}) conflicts on {len(files)} files: {', '.join(files[:10])}")
        later = set().union(*(touched(work, c) for c in commits[index + 1:])) if commits[index + 1:] else set()
        for path in files:
            if git("cat-file", "-e", f"{reference}:{path}", cwd=work, check=False).returncode == 0:
                git("checkout", reference, "--", path, cwd=work)
            else:
                git("rm", "--quiet", "-f", "--", path, cwd=work)
        git("add", "-A", cwd=work)
        bleed = sorted(set(files) & later)
        done = git("cherry-pick", "--continue", cwd=work, check=False, env=env)
        if done.returncode != 0:
            git("cherry-pick", "--skip", cwd=work, check=False)
        out.outcomes.append((commit, "resolved", files + ([f"(later commits also touch: {', '.join(bleed)})"] if bleed else [])))
    out.head = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    if reference is not None:
        out.residual = git("diff", "--name-only", out.head, reference, cwd=work).stdout.split()
        if out.residual:
            if not reconcile:
                raise StackError(EX_DIVERGED, f"stack tree differs from the reference in {len(out.residual)} files: {', '.join(out.residual[:10])}")
            tree = tree_of(work, reference)
            out.head = git("commit-tree", tree, "-p", out.head, "-m",
                           "chore(fork): reconcile the patch stack with its reference tree\n\nFiles: " + ", ".join(out.residual),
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
        publish(repo, work, result.head, STACK_REF, args.replace)
        publish(repo, work, tip, SYNCED_REF, args.replace)  # the main this stack is equivalent to
        identical = tree_of(repo, result.head) == tree_of(repo, tip)
        log(f"{STACK_REF} -> {result.head[:12]}; tree identical to {tip[:12]}: {identical}")
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


def merged_reference(work: Path, main: str, onto: str) -> str | None:
    proc = git("merge-tree", "--write-tree", "--no-messages", main, onto, cwd=work, check=False)
    return proc.stdout.splitlines()[0] if proc.returncode == 0 else None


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
        base = git("merge-base", stack, onto, cwd=work).stdout.strip()
        commits = git("rev-list", "--reverse", "--topo-order", "--no-merges", f"{base}..{stack}", cwd=work).stdout.split()
        main = rev(repo, args.main) if args.main else None
        if main:
            synced = optional_ref(repo, SYNCED_REF)
            if not synced:
                raise StackError(EX_USAGE, f"{SYNCED_REF} is missing: run build first, it records the main the stack matches")
            if git("merge-base", "--is-ancestor", synced, main, cwd=work, check=False).returncode != 0:
                raise StackError(EX_ERROR, f"main no longer contains {synced[:12]}, the main the stack was last synced with; main was rewritten")
            # Whatever people pushed after that point is not in the stack yet: replay it on top.
            added = git("rev-list", "--reverse", "--topo-order", "--no-merges", f"{synced}..{main}", cwd=work).stdout.split()
            if added:
                log(f"absorbing {len(added)} commit(s) that landed on main since {synced[:12]}")
            commits += added
        reference = args.reference
        if reference:
            reference = tree_of(work, reference)
        elif main:
            reference = merged_reference(work, main, onto)
            log("reference: " + ("the clean merge of main and the new base" if reference else "none (main and the new base conflict)"))
        result = replay(work, commits, onto, reference, args.reconcile)
        report(result, onto)
        if args.dry_run:
            log("dry run: stack ref not moved")
            return 0
        publish(repo, work, result.head, STACK_REF, True)
        if main:
            publish(repo, work, main, SYNCED_REF, True)  # every non-merge commit of main is now carried by the stack
        log(f"{STACK_REF} -> {result.head[:12]}" +(f"; tree identical to reference: {reference is not None}" if reference else ""))
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


def cmd_join(repo: Path, args) -> int:
    stack, main = optional_ref(repo, STACK_REF), rev(repo, args.main)
    if not stack:
        raise StackError(EX_USAGE, "no stack to join")
    synced = optional_ref(repo, SYNCED_REF)
    root, work = scratch_clone(repo)
    try:
        # a join must lose nothing: refuse while main has commits the stack has not absorbed
        pending = git("rev-list", "--no-merges", f"{synced}..{main}", cwd=work).stdout.split() if synced else ["?"]
        if pending:
            raise StackError(EX_ERROR, f"main has {len(pending)} commit(s) the stack has not absorbed; run advance --main {args.main} first")
        lost = git("diff", "--name-only", main, stack, cwd=work).stdout.split()
        log(f"join changes {len(lost)} files relative to main")
        commit = git(
            "commit-tree", tree_of(work, stack), "-p", main, "-p", stack, "-m",
            args.message or f"merge: replace the fork's merge history with the linear patch stack\n\nTree equals {stack}",
            cwd=work, env={"GIT_AUTHOR_NAME": "fork-stack", "GIT_AUTHOR_EMAIL": "fork-stack@localhost",
                            "GIT_COMMITTER_NAME": "fork-stack", "GIT_COMMITTER_EMAIL": "fork-stack@localhost"},
        ).stdout.strip()
        if git("merge-base", "--is-ancestor", main, commit, cwd=work, check=False).returncode != 0:
            raise StackError(EX_ERROR, "join is not a fast-forward of main")
        publish(repo, work, commit, SYNCED_REF, True)
        print(commit)
        log(f"{SYNCED_REF} -> {commit[:12]}; fast-forward main with: git merge --ff-only {commit[:12]} (then push main normally)")
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


def cmd_status(repo: Path, _args) -> int:
    for ref in (STACK_REF, SYNCED_REF):
        value = optional_ref(repo, ref)
        print(f"{ref} {value or '-'}")
    return 0


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["build", "advance", "join", "status"])
    parser.add_argument("--repo", default=str(Path.home() / "Projects/t3code-personal"))
    parser.add_argument("--base")
    parser.add_argument("--tip")
    parser.add_argument("--onto")
    parser.add_argument("--main")
    parser.add_argument("--reference")
    parser.add_argument("--message")
    parser.add_argument("--replace", action="store_true", help="build: move an existing local stack ref")
    parser.add_argument("--reconcile", action="store_true", help="close a tree difference with one visible commit instead of failing")
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    try:
        need = {"build": ("base", "tip"), "advance": ("onto",), "join": ("main",), "status": ()}[args.command]
        for name in need:
            if not getattr(args, name):
                raise StackError(EX_USAGE, f"{args.command} needs --{name}")
        return {"build": cmd_build, "advance": cmd_advance, "join": cmd_join, "status": cmd_status}[args.command](Path(args.repo).resolve(), args)
    except StackError as error:
        log(str(error))
        return error.code


if __name__ == "__main__":
    sys.exit(main())
