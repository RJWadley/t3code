#!/usr/bin/env python3
"""Release notes for a private fork release: what upstream changed, what the fork carries, what changed since the last one.

    release_notes.py generate --repo R --context ctx.json --version 0.2.N --stage DIR [--ledger releases.json]
    release_notes.py inject   --stage DIR --latest latest.yml           # compact summary into the update manifest
    release_notes.py record   --stage DIR --ledger releases.json        # after a SUCCESSFUL publication only

`ctx.json` is what the sync that produced the candidate wrote: upstream tag and commit, candidate, stack head, tree,
and (when a PR is tracked) what happened to it. Nothing here reads the clock: the same inputs give the same bytes.

Notes are written once per version. A retry (a build that failed, a publish that was interrupted) finds `release.json`
in the stage and reuses it untouched, and refuses to overwrite notes made for a different candidate. They compare with
the PREVIOUS SUCCESSFUL PUBLICATION: the last entry of the ledger, which `record` appends only after the feed has the
release, so a failed attempt never becomes "the previous release".

Two outputs: `release-notes.md` (full, signed into the feed beside the installers) and a compact bullet summary that
goes into `latest.yml` as `releaseNotes`, which the desktop updater shows. That parser drops headings and keeps eight
short bullets, so each bullet names its side ("Upstream:", "Fork:", "Captain:").
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

UPSTREAM_URL = "https://github.com/pingdotgg/t3code"
MAX_UPSTREAM_LINES = 60
MAX_BULLET = 220


class NotesError(Exception):
    pass


def git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, text=True, capture_output=True, env={**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"})
    if check and proc.returncode != 0:
        raise NotesError(f"git {' '.join(args)} failed: {proc.stderr.strip()[-200:]}")
    return proc.stdout


def has_commit(repo: Path, sha: str) -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo, capture_output=True).returncode == 0


def patch_id(repo: Path, commit: str) -> str:
    shown = subprocess.run(["git", "show", "--format=", commit], cwd=repo, capture_output=True, text=True).stdout
    out = subprocess.run(["git", "patch-id", "--stable"], cwd=repo, input=shown, capture_output=True, text=True).stdout.split()
    return out[0] if out else ""


def pr_link(subject: str) -> str:
    match = re.search(r"\(#(\d+)\)\s*$", subject)
    return f" ([#{match.group(1)}]({UPSTREAM_URL}/pull/{match.group(1)}))" if match else ""


def version_number(version: str) -> int:
    return int(version.rsplit(".", 1)[1])


# --- Ledger of successful publications ---------------------------------------------------------


def load_ledger(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {"version": 1, "releases": []}
    if data.get("version") != 1 or not isinstance(data.get("releases"), list):
        raise NotesError(f"{path} has an unexpected shape; refusing to guess")
    return data


def previous_publication(ledger: dict, version: str) -> dict | None:
    earlier = [r for r in ledger["releases"] if version_number(r["version"]) < version_number(version)]
    return max(earlier, key=lambda r: version_number(r["version"]), default=None)


def nightly_tag_at(repo: Path, sha: str) -> str | None:
    tags = [t for t in git(repo, "tag", "--points-at", sha, check=False).split() if re.fullmatch(r"v\d+\.\d+\.\d+-nightly\.\d{8}\.\d+", t)]
    return sorted(tags)[-1] if tags else None


def feed_publication(feed: Path, repo: Path, version: str, captain_head: str | None = None) -> dict | None:
    """The newest release the PRIVATE FEED holds below `version`, read from its signed `source.txt`, shaped like a ledger entry.

    The ledger only began with the per-nightly cadence, so before its first entry the last signed release is the real previous
    publication, not nothing. Its personal commits are what its fork commit carried on top of its upstream commit; a commit that is not
    in `repo` leaves that part out rather than guessed. The Captain head it shipped (the legacy port's, from tracked-prs.json) is `captain_head`."""
    import release_source

    held = [(m[1], path) for path in feed.glob("v0.2.*") if (m := re.fullmatch(r"v(0\.2\.[1-9][0-9]*)", path.name)) and version_number(m[1]) < version_number(version)]
    if not held:
        return None
    found, path = max(held, key=lambda item: version_number(item[0]))
    try:
        pinned = release_source.parse_source((path / "source.txt").read_text())
    except (OSError, release_source.PinError):
        return None
    if pinned["version"] != found:
        return None
    entry = {"version": found, "upstream_tag": nightly_tag_at(repo, pinned["upstream"]) or pinned["upstream"][:12], "upstream_sha": pinned["upstream"],
             "tree": pinned["tree"], "candidate": None, "fork": pinned["fork"], "fork_commits": None, "captain": None, "previous": None, "from_feed": True}
    if has_commit(repo, pinned["upstream"]) and has_commit(repo, pinned["fork"]):
        entry["fork_commits"] = [{"subject": c["subject"], "patch_id": c["patch_id"]} for c in fork_commits(repo, pinned["upstream"], pinned["fork"])]
    if captain_head:
        entry["captain"] = {"head": captain_head}
    return entry


def record(stage: Path, ledger_path: Path) -> bool:
    entry = json.loads((stage / "release.json").read_text())
    ledger = load_ledger(ledger_path)
    if any(r["version"] == entry["version"] for r in ledger["releases"]):
        return False  # a replayed publication does not add a second entry
    ledger["releases"].append(entry)
    ledger["releases"].sort(key=lambda r: version_number(r["version"]))
    tmp = ledger_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, ledger_path)
    return True


# --- Notes -------------------------------------------------------------------------------------


def fork_commits(repo: Path, upstream: str, stack_head: str) -> list[dict]:
    out = []
    for line in git(repo, "log", "--no-merges", "--reverse", "--format=%H%x1f%an%x1f%s%x1f%b%x1e", f"{upstream}..{stack_head}").split("\x1e"):
        if not line.strip():
            continue
        sha, author, subject, body = line.strip("\n").split("\x1f", 3)
        captain = "Upstream-PR:" in body or bool(re.search(r"\bcaptain", subject, re.I))
        out.append({"sha": sha, "author": author, "subject": subject.strip(), "patch_id": patch_id(repo, sha), "captain": captain})
    return out


def compare_fork(current: list[dict], previous: list[dict] | None) -> dict:
    if previous is None:
        return {"first": True, "added": current, "adapted": [], "retired": [], "unchanged": []}
    before = {c["subject"]: c for c in previous}
    now = {c["subject"]: c for c in current}
    return {
        "first": False,
        "added": [c for c in current if c["subject"] not in before],
        "adapted": [c for c in current if c["subject"] in before and before[c["subject"]]["patch_id"] != c["patch_id"]],
        "retired": [c for c in previous if c["subject"] not in now],
        "unchanged": [c for c in current if c["subject"] in before and before[c["subject"]]["patch_id"] == c["patch_id"]],
    }


def captain_section(repo: Path, ctx: dict, prev: dict | None, config_exclusions: list[dict]) -> tuple[list[str], dict | None, list[str]]:
    pr = ctx.get("pr")
    if not pr:
        return [], None, []
    plan = pr.get("plan") or {}
    applied = pr.get("applied", [])
    head = (plan.get("head") or "")
    before = ((prev or {}).get("captain") or {}).get("head")
    lines = [f"### Captain: upstream PR #{pr['number']}", ""]
    lines.append(f"- The fork follows [pingdotgg/t3code#{pr['number']}]({UPSTREAM_URL}/pull/{pr['number']}) until upstream merges it. State: {plan.get('state', 'unknown')}; action this release: {plan.get('action', 'none')}.")
    if head:
        lines.append(f"- PR head carried: `{head[:11]}`" + (f" (previous release: `{before[:11]}`)" if before and before != head else " (unchanged since the previous release)" if before else ""))
    summary = []
    if applied:
        lines += ["", f"**Ported into this release ({len(applied)} PR commit(s)):**", ""]
        for sha in applied:
            subject = git(repo, "log", "-1", "--format=%an: %s", sha, check=False).strip() if has_commit(repo, sha) else sha[:11]
            lines.append(f"- `{sha[:11]}` {subject}")
        summary.append(f"Captain: PR #{pr['number']} advanced to {head[:7]} (+{len(applied)} commit{'s' if len(applied) != 1 else ''} this release)")
    elif plan.get("action") == "drop":
        summary.append(f"Captain: PR #{pr['number']} merged upstream; the fork's port was retired")
    elif before and head and before != head:
        summary.append(f"Captain: PR #{pr['number']} head moved from {before[:7]} to {head[:7]} since the previous release")
    else:
        summary.append(f"Captain: PR #{pr['number']} unchanged" + (f" at {head[:7]}" if head else ""))
    review = plan.get("review") or []
    if review:
        lines += ["", "**Not ported yet (needs a person):**", ""]
        for item in review:
            lines.append(f"- {item['kind']}: {item['detail'][:200]}")
        summary.append(f"Captain: newer PR commits wait for review ({review[0]['kind']})")
    if config_exclusions:
        lines += ["", "**Left out on purpose** (tracked-prs.json):", ""]
        lines += [f"- `{e['sha'][:11]}`: {e['reason']}" for e in config_exclusions]
    lines.append("")
    return lines, {"number": pr["number"], "head": head, "applied": applied}, summary


def build(repo: Path, ctx: dict, version: str, prev: dict | None, config_exclusions: list[dict] | None = None) -> tuple[str, list[str], dict]:
    tag, upstream = ctx["tag"], ctx["upstream"]
    release_url = f"{UPSTREAM_URL}/releases/tag/{tag}"
    current = fork_commits(repo, upstream, ctx["stack_head"])
    delta = compare_fork(current, (prev or {}).get("fork_commits"))
    lines = [f"# T3 Personal {version}", "", f"**Built on upstream nightly [`{tag}`]({release_url})** (`{upstream[:12]}`).", ""]
    if prev:
        lines.append(f"Compared with the previous publication, **{prev['version']}** (upstream `{prev['upstream_tag']}`)"
                     + (", read from the private feed's signed source" if prev.get("from_feed") else "")
                     + f": [upstream compare]({UPSTREAM_URL}/compare/{prev['upstream_tag']}...{tag}).")
    else:
        lines.append("This is the first release the notes can compare against: nothing earlier is recorded.")
    lines += ["", "## Upstream changes", ""]
    upstream_count = None
    if prev and has_commit(repo, prev["upstream_sha"]):
        entries = [l for l in git(repo, "log", "--no-merges", "--format=%h%x1f%s", f"{prev['upstream_sha']}..{upstream}").splitlines() if l]
        upstream_count = len(entries)
        lines.append(f"{upstream_count} change(s) from `{prev['upstream_tag']}` to `{tag}`:" if entries else f"None: `{tag}` carries no commit after `{prev['upstream_tag']}`.")
        lines.append("")
        for entry in entries[:MAX_UPSTREAM_LINES]:
            sha, subject = entry.split("\x1f", 1)
            lines.append(f"- `{sha}` {re.sub(r'\s*\(#\d+\)\s*$', '', subject)}{pr_link(subject)}")
        if len(entries) > MAX_UPSTREAM_LINES:
            lines.append(f"- … and {len(entries) - MAX_UPSTREAM_LINES} more: see the compare link above.")
    elif prev:
        lines.append(f"The previous upstream commit `{prev['upstream_sha'][:12]}` is not available here, so the list is left out: see the compare link above.")
    else:
        lines.append(f"See the [upstream release]({release_url}).")
    lines += ["", "## Fork changes (carried on top of upstream)", ""]
    captain = [c for c in current if c["captain"]]
    other = [c for c in current if not c["captain"]]
    label = {c["subject"]: "new" for c in delta["added"]}
    label.update({c["subject"]: "re-adapted to this upstream" for c in delta["adapted"]})
    if delta["first"] and prev:
        lines.append(f"{len(current)} personal commit(s) (the previous release's commits are not available here to compare with).")
    elif delta["first"]:
        lines.append(f"{len(current)} personal commit(s) (no earlier publication to compare with).")
    else:
        lines.append(f"{len(current)} personal commit(s): {len(delta['added'])} new, {len(delta['adapted'])} re-adapted to this upstream, "
                     f"{len(delta['retired'])} retired, {len(delta['unchanged'])} carried unchanged.")
    for title, group in (("Captain", captain), ("Other fork changes", other)):
        if not group:
            continue
        lines += ["", f"### {title}", ""]
        for c in group:
            lines.append(f"- {c['subject']} ({c['author']})" + (f" **[{label[c['subject']]}]**" if c["subject"] in label and not delta["first"] else ""))
    if delta["retired"]:
        lines += ["", "### Retired since the previous release", ""]
        lines += [f"- {c['subject']}" for c in delta["retired"]]
    cap_lines, cap_entry, cap_summary = captain_section(repo, ctx, prev, config_exclusions or [])
    if cap_lines:
        lines += [""] + cap_lines
    lines += ["", "## Source", "", f"Pinned to fork `{ctx['fork'][:12]}` plus the signed patch; tree `{ctx['tree'][:12]}`; upstream `{upstream[:12]}`.", ""]

    bullets = [f"Built on upstream nightly {tag}: {release_url}",
               (f"Upstream: {upstream_count} change(s) since {prev['upstream_tag']}" if upstream_count is not None
                else "Upstream: first tracked release" if not prev else f"Upstream: see {UPSTREAM_URL}/compare/{prev['upstream_tag']}...{tag}")]
    bullets.append("Fork: " + (f"{len(current)} personal commit(s)" if delta["first"] else
                              f"{len(delta['added'])} new, {len(delta['adapted'])} re-adapted, {len(delta['retired'])} retired, {len(delta['unchanged'])} unchanged"))
    bullets += [f"Fork new: {c['subject']}" for c in delta["added"][:3]]
    bullets += cap_summary
    entry = {"version": version, "upstream_tag": tag, "upstream_sha": upstream, "tree": ctx["tree"], "candidate": ctx["candidate"],
             "fork": ctx["fork"], "fork_commits": [{"subject": c["subject"], "patch_id": c["patch_id"]} for c in current],
             "captain": cap_entry, "previous": prev["version"] if prev else None}
    short = [b if len(b) <= MAX_BULLET else b[: MAX_BULLET - 1] + "…" for b in bullets][:8]
    return "\n".join(lines).rstrip() + "\n", short, entry


def generate(repo: Path, ctx: dict, version: str, stage: Path, ledger_path: Path | None, config_exclusions: list[dict] | None = None,
             feed: Path | None = None, captain_head: str | None = None) -> dict:
    stage.mkdir(parents=True, exist_ok=True)
    existing = stage / "release.json"
    if existing.exists():
        old = json.loads(existing.read_text())
        if old["version"] != version or old["candidate"] != ctx["candidate"] or old["tree"] != ctx["tree"]:
            raise NotesError(f"{stage} already holds notes for {old['version']} / candidate {old['candidate'][:12]}; refusing to overwrite them with different ones")
        return old  # a retry: the same notes, unchanged
    prev = previous_publication(load_ledger(ledger_path), version) if ledger_path else None
    if prev is None and feed is not None:
        prev = feed_publication(feed, repo, version, captain_head)  # nothing recorded yet: the last signed release is still the one before this
    markdown, bullets, entry = build(repo, ctx, version, prev, config_exclusions)
    entry["summary"] = bullets
    (stage / "release-notes.md").write_text(markdown)
    tmp = existing.with_suffix(".tmp")
    tmp.write_text(json.dumps(entry, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, existing)  # written last: its presence means the notes are complete
    return entry


def inject(stage: Path, latest: Path) -> None:
    """Put the compact summary into the update manifest as `releaseNotes`, replacing any earlier one (idempotent)."""
    entry = json.loads((stage / "release.json").read_text())
    text = latest.read_text()
    text = re.sub(r"^releaseNotes:.*?(?=^\S|\Z)", "", text, flags=re.M | re.S).rstrip("\n") + "\n"
    # The desktop updater lists a manifest's bullets last-first, so write them bottom-up: it then shows the upstream tag first.
    block = "releaseNotes: |\n" + "".join(f"  - {line}\n" for line in reversed(entry["summary"]))
    latest.write_text(text + block)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["generate", "inject", "record"])
    parser.add_argument("--repo")
    parser.add_argument("--context")
    parser.add_argument("--version")
    parser.add_argument("--stage", required=True)
    parser.add_argument("--ledger")
    parser.add_argument("--latest")
    parser.add_argument("--config", help="tracked-prs.json, for the exclusions listed under Captain")
    parser.add_argument("--feed", help="the private feed: its newest signed release below this one is the previous publication until the ledger has one (default: `feed` beside the ledger)")
    args = parser.parse_args(argv)
    try:
        stage = Path(args.stage)
        if args.command == "generate":
            ctx = json.loads(Path(args.context).read_text())
            exclusions, captain_head = [], None
            if args.config and ctx.get("pr"):
                data = json.loads(Path(args.config).read_text())
                tracked = data.get("prs", {}).get(ctx["pr"].get("key", ""), {})
                exclusions = tracked.get("exclude_commits", [])
                legacy = tracked.get("legacy_ports", [])
                captain_head = legacy[-1].get("through") if legacy else None  # what the releases before the ledger carried
            feed = Path(args.feed) if args.feed else Path(args.ledger).parent / "feed" if args.ledger else None
            entry = generate(Path(args.repo), ctx, args.version, stage, Path(args.ledger) if args.ledger else None, exclusions, feed, captain_head)
            print(json.dumps({"version": entry["version"], "previous": entry["previous"], "summary": entry["summary"]}))
        elif args.command == "inject":
            inject(stage, Path(args.latest))
        else:
            print("recorded" if record(stage, Path(args.ledger)) else "already recorded")
        return 0
    except (NotesError, OSError, ValueError, KeyError) as error:
        print(f"release-notes: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
