#!/usr/bin/env python3
"""Pin one build to one exact source, the way every target (WSL, Android, Mac) will reproduce it.

    release_source.py pin   --repo R --candidate <sha> --upstream <sha> --version 0.2.N --out DIR
    release_source.py check --repo R --out DIR            # replay the pinned source like the Mac does

A candidate is the commit a stack sync produced: parents (the fork `main` it was built from, the exact upstream
tag). The pin is `source.txt` (`Fork`, `Upstream`, `Tree`, `Version`, exactly as the Mac's verifier requires) and
`rebase.patch`, the diff from `Fork` to the candidate's tree. `Fork` is the candidate's FIRST PARENT, never the live
`main`: main may have moved since, and a patch against a moved main would silently undo what landed on it. `Fork` must
be a commit the Mac can fetch from the fork remote, which is the public main the candidate was built from, so no
candidate ever has to become a public ref.

`check` is the Mac's reconstruction: start from `Fork`, apply `rebase.patch`, and the tree must equal `Tree`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SHA = re.compile(r"^[0-9a-f]{40}$")


class PinError(Exception):
    pass


def git(repo: Path, *args: str, env: dict | None = None, input: bytes | None = None, text: bool = True):
    proc = subprocess.run(["git", *args], cwd=repo, env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", **(env or {})},
                          capture_output=True, input=input, text=text and input is None)
    if proc.returncode != 0:
        raise PinError(f"git {' '.join(args)} failed: {(proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode())[-300:]}")
    return proc.stdout


def pin(repo: Path, candidate: str, upstream: str, version: str, out: Path) -> dict:
    for name, value in (("candidate", candidate), ("upstream", upstream)):
        if not SHA.match(value):
            raise PinError(f"{name} must be a full commit id")
    if not re.fullmatch(r"0\.2\.[1-9]\d*", version):
        raise PinError(f"bad version {version!r}")
    parents = git(repo, "rev-list", "--parents", "-n", "1", candidate).split()[1:]
    if not parents:
        raise PinError("the candidate has no parent to pin the fork to")
    fork = parents[0]
    if subprocess.run(["git", "merge-base", "--is-ancestor", upstream, candidate], cwd=repo).returncode != 0:
        raise PinError("the candidate does not contain the upstream commit it claims to be built on")
    tree = git(repo, "rev-parse", f"{candidate}^{{tree}}").strip()
    patch = git(repo, "diff", "--binary", "--no-renames", fork, candidate, text=False)
    out.mkdir(parents=True, exist_ok=True)
    (out / "rebase.patch").write_bytes(patch)
    (out / "source.txt").write_text(f"Fork {fork}\nUpstream {upstream}\nTree {tree}\nVersion {version}\n")
    return {"fork": fork, "upstream": upstream, "tree": tree, "version": version, "patch_bytes": len(patch)}


def parse_source(text: str) -> dict:
    match = re.fullmatch(r"Fork ([0-9a-f]{40})\nUpstream ([0-9a-f]{40})\nTree ([0-9a-f]{40})\nVersion (0\.2\.[1-9][0-9]*)\n", text)
    if not match:
        raise PinError("source.txt is not in the exact four-line form the verifiers require")
    return dict(zip(("fork", "upstream", "tree", "version"), match.groups()))


def reconstruct(repo: Path, out: Path) -> str:
    """Replay the pinned source and return the tree it yields (the Mac's `reconstruct_tree`)."""
    pinned = parse_source((out / "source.txt").read_text())
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git(repo, "read-tree", pinned["fork"], env=env)
        patch = (out / "rebase.patch").read_bytes()
        git(repo, "apply", "--cached", "--allow-empty", "-", env=env, input=patch)
        return git(repo, "write-tree", env=env).strip()


def check(repo: Path, out: Path) -> dict:
    pinned = parse_source((out / "source.txt").read_text())
    got = reconstruct(repo, out)
    if got != pinned["tree"]:
        raise PinError(f"replaying the pinned source gives tree {got}, not the signed {pinned['tree']}")
    return pinned


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["pin", "check"])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--candidate")
    parser.add_argument("--upstream")
    parser.add_argument("--version")
    args = parser.parse_args(argv)
    try:
        repo, out = Path(args.repo), Path(args.out)
        if args.command == "pin":
            if not (args.candidate and args.upstream and args.version):
                raise PinError("pin needs --candidate, --upstream and --version")
            result = pin(repo, args.candidate, args.upstream, args.version, out)
            check(repo, out)  # never hand out a pin that does not replay
        else:
            result = check(repo, out)
        print(json.dumps(result))
        return 0
    except PinError as error:
        print(f"release-source: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
