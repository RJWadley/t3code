"""Recorded merge-conflict resolutions that apply only to the exact inputs they were written for.

A resolution set is a directory under `resolutions/` (or $T3_FORK_SYNC_RESOLUTIONS) holding `manifest.json` and `resolved/<path>.resolved`.
Each manifest entry names a path, the blob ids of its three sides (`ours`, `base`, `theirs`) and the blob of the resolved file.

The cadence calls `reference_for` when advancing the stack onto a nightly would conflict. A path is resolved only when ALL THREE
sides are byte-identical to the recorded ones; if any conflicted path has no exact match the answer is None and nothing is guessed:
the sync stops and reports which path moved and on which side. When every conflicted path matches, the result is a REFERENCE TREE
(the merge with each conflicted path replaced by its recorded resolution) that the stack replay must land on exactly, which the
existing verification then enforces. Unrelated changes on either side do not matter: only the conflicted files' blobs are compared.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

import fork_stack
from fork_stack import git


# A recorded file keeps its source name plus this suffix, so the repository's lint, type check, test discovery and unused-file
# check never treat a recorded copy of another file as code. Only its blob id matters, and that is unchanged.
RESOLVED_SUFFIX = ".resolved"


def directory() -> Path:
    return Path(os.environ.get("T3_FORK_SYNC_RESOLUTIONS") or Path(__file__).with_name("resolutions"))


def fingerprint(root: Path | None = None) -> str:
    """A short digest of everything recorded. A blocked tag waits on it, so a resolution that lands changes what it waits for."""
    base = root or directory()
    digest = hashlib.sha256()
    try:
        for path in sorted(p for p in base.rglob("*") if p.is_file()):
            digest.update(str(path.relative_to(base)).encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    except OSError:
        return "unreadable"
    return digest.hexdigest()[:12]


def entries(root: Path) -> dict[str, list[tuple[dict, Path]]]:
    found: dict[str, list[tuple[dict, Path]]] = {}
    for manifest in sorted(root.glob("*/manifest.json")):
        for entry in json.loads(manifest.read_text())["conflicts"]:
            found.setdefault(entry["path"], []).append((entry, manifest.parent))
    return found


def blob(work: Path, revision: str, path: str) -> str:
    return git("rev-parse", "-q", "--verify", f"{revision}:{path}", cwd=work, check=False).stdout.strip()


def reference_for(work: Path, stack: str, synced: str, main: str, onto: str, root: Path | None = None) -> tuple[str | None, list[str]]:
    """(reference tree, notes) for advancing `stack` onto `onto`; the tree is None when there is nothing to resolve or when
    some conflicted path has no resolution recorded for exactly its current inputs (the notes say which and why)."""
    tree, conflicted, clean = fork_stack.stacked_reference(work, stack, synced, main, onto)
    if clean:
        return None, []
    known = entries(root or directory())
    base = git("merge-base", stack, onto, cwd=work).stdout.strip()
    notes, chosen = [], {}
    for path in conflicted:
        got = {"ours": blob(work, stack, path), "base": blob(work, base, path), "theirs": blob(work, onto, path)}
        candidates = known.get(path, [])
        if not candidates:
            notes.append(f"{path}: no resolution recorded")
            continue
        match = [(e, d) for e, d in candidates if all(got[side] == e[side] for side in got)]
        if match:
            chosen[path] = match[0]
        else:
            moved = sorted({side for e, _ in candidates for side in got if got[side] != e[side]})
            notes.append(f"{path}: recorded resolution is for other inputs (moved: {', '.join(moved)})")
    if notes:
        return None, notes
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git("read-tree", tree, cwd=work, env=env)
        for path, (entry, folder) in chosen.items():
            written = _hash_object(work, folder / "resolved" / (path + RESOLVED_SUFFIX))
            if written != entry["resolved"]:
                return None, [f"{path}: the recorded resolved file does not match its recorded id"]
            mode = git("ls-tree", tree, "--", path, cwd=work).stdout.split()[0]
            git("update-index", "--add", "--cacheinfo", f"{mode},{written},{path}", cwd=work, env=env)
        return git("write-tree", cwd=work, env=env).stdout.strip(), [f"{len(chosen)} conflicted path(s) resolved from recorded inputs: " + ", ".join(sorted(chosen))]


def _hash_object(work: Path, path: Path) -> str:
    return git("hash-object", "-w", str(path), cwd=work).stdout.strip()
