#!/usr/bin/env python3
"""Tell the Improvement Lead thread when a private release cannot be built on the Mac, once per episode.

    mac_alerts.py check [--dry-run]

Run by pull-mac.sh on every WSL tick (best effort). It asks the Mac, over the same SSH route pull-mac.sh already uses,
which versions failed to build (the builder leaves failed-<version> and a build log) and which were skipped on purpose,
and it looks at what the private feed holds that the Mac has not built. Messages go to ONE thread through `t3 thread send`,
the route the other release watchers use. Nothing here sends a phone notification.

Dedupe: an incident is a fingerprint (`failed:<version>`, `stalled:<version>`). It is announced once; a reminder follows at
most once a day while it lasts; one "recovered" note ends it. The Mac retrying a failed build every six hours is the same
incident. A send that fails is not recorded, so the next tick tries again. An unreachable Mac is not a failure; it only
shows up as a stalled release if something has been waiting too long.

    mac_alerts.py published [--dry-run]

The good news, once per version: a Mac release is announced when it is PUBLISHED in the private feed (`feed/mac/v<version>/`
with a SHA256SUMS whose ed25519 signature verifies against the release key and whose digests match the files on disk, and
`feed/mac/latest-mac.yml` at or past it), not when the Mac merely finishes building it. It reads only the WSL feed, so an
unreachable or sleeping Mac neither blocks nor fakes it. Only versions from the `since` mark on are announced: the first run
sets it to the oldest release the Mac has not yet published (T3_MAC_PUBLISHED_SINCE overrides it), so old releases are never
announced, while a drain that publishes several in order announces each one. A version is recorded as announced only after
the send succeeded, so a failed or held send is retried on the next tick and a sent one is never repeated. `check` does this
too (catch-up); pull-mac.sh also runs `published` right after a drain.

Environment: T3_ALERT_THREAD (default: the Improvement Lead thread), T3_ALERT_STALL_HOURS (6), T3_ALERT_REMIND_HOURS (24),
T3_MAC_PUBLISHED_SINCE (first version to announce), T3_RELEASE_PUBLIC (base64 DER release key, for tests).
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

THREAD = "thread:import:0c4b4354d9fc562feaa8f26b77ab8fb9"
def root() -> Path:
    return Path(os.environ["HOME"]) / ".local/share/t3-personal"


# Run as `sh -s` on the Mac: its login shell is zsh, where a glob with no match (no `failed-*` file, the normal case) aborts the
# whole script, which then looked like an unreachable Mac. Under sh an unmatched glob stays literal and `[ -e ]` skips it.
REMOTE = r"""
S="$HOME/t3-fork/local-fallback"
echo OK
for f in "$S"/failed-*; do
  [ -e "$f" ] || continue
  v=${f##*/failed-}
  echo "FAILED $v $(stat -c %Y "$f" 2>/dev/null || stat -f %m "$f")"
  tail -n 8 "$S/build-$v.log" 2>/dev/null | sed "s/^/LOG $v /"
done
if [ -f "$S/skip-versions" ]; then sed "s/^/SKIP /" "$S/skip-versions"; fi
for d in "$HOME"/t3-fork/local-releases/0.2.*; do
  [ -s "$d/SHA256SUMS" ] && echo "BUILT ${d##*/}"
done
pid=$(cat "$S/lock/pid" 2>/dev/null)
if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
  v=$(ls -t "$S"/build-*.log 2>/dev/null | head -n 1); v=${v##*/build-}; v=${v%.log}
  echo "BUILDING ${v:-unknown} $(ps -o etime= -p "$pid" 2>/dev/null | tr -d ' ')"
fi
exit 0
"""


def elapsed_seconds(etime: str) -> int:
    """ps's `[[dd-]hh:]mm:ss`."""
    days, _, clock = etime.rpartition("-")
    parts = [int(p) for p in clock.split(":")]
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds + (int(days) * 86400 if days else 0)


def number(version: str) -> int:
    return int(version.rsplit(".", 1)[1])


def ask_mac() -> dict | None:
    """The Mac's view, or None when it cannot be reached (which is not, by itself, a failure)."""
    proc = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12", "robbie", "sh", "-s"], input=REMOTE, text=True, capture_output=True)
    # Reached means the script answered, whatever its exit status; an unreachable Mac never prints OK.
    if not proc.stdout.startswith("OK"):
        return None
    view = {"failed": {}, "log": {}, "skip": set(), "built": set(), "building": None}
    for line in proc.stdout.splitlines()[1:]:
        kind, _, rest = line.partition(" ")
        if kind == "FAILED":
            version, _, mtime = rest.partition(" ")
            view["failed"][version] = int(mtime)
        elif kind == "LOG":
            version, _, text = rest.partition(" ")
            view["log"].setdefault(version, []).append(text)
        elif kind == "SKIP":
            view["skip"].add(rest.strip())
        elif kind == "BUILT":
            view["built"].add(rest.strip())
        elif kind == "BUILDING":
            version, _, etime = rest.partition(" ")
            try:
                view["building"] = {"version": version, "seconds": elapsed_seconds(etime.strip())}
            except ValueError:
                view["building"] = {"version": version, "seconds": 0}
    return view


def feed_pending() -> dict[str, float]:
    """Versions the WSL feed holds that are newer than the newest published Mac build, with when each was published."""
    published = 0
    try:
        match = re.search(r"^version: 0\.2\.(\d+)$", (root() / "feed/mac/latest-mac.yml").read_text(), re.M)
        published = int(match[1]) if match else 0
    except FileNotFoundError:
        pass
    out = {}
    for path in (root() / "feed").glob("v0.2.*"):
        if re.fullmatch(r"v0\.2\.[1-9]\d*", path.name) and number(path.name[1:]) > published:
            out[path.name[1:]] = path.stat().st_mtime
    return out


def incidents(view: dict | None, pending: dict[str, float], now: float, stall_hours: float) -> dict[str, str]:
    """fingerprint -> message, for everything wrong right now."""
    found = {}
    if view:
        for version, mtime in view["failed"].items():
            if version in view["skip"] or version in view["built"]:
                continue
            tail = "\n".join(view["log"].get(version, [])[-6:])
            found[f"failed:{version}"] = (f"Mac build of {version} failed (the builder retries every 6 hours and later Mac releases wait for it).\n"
                                           f"Log: ~/t3-fork/local-fallback/build-{version}.log on the Mac." + (f"\nLast lines:\n{tail}" if tail else "")
                                           + f"\nIf it can never build, list it in ~/t3-fork/local-fallback/skip-versions.")
    building = view["building"] if view else None
    if building and building["seconds"] / 3600 >= stall_hours:  # a build that has run this long is hung, not progress
        found[f"stalled:{building['version']}"] = (f"The Mac's build of {building['version']} has been running for {building['seconds'] / 3600:.0f}h "
                                                    "and has not finished: it may be hung. PC and Android are published; the Mac feed waits.")
    for version, published in pending.items():
        if building:  # the Mac is working through its queue: waiting behind a live build is not a stall
            break
        waited = (now - published) / 3600
        built = view and version in view["built"]
        if built or waited < stall_hours or (view and f"failed:{version}" in found) or (view and version in view["skip"]):
            continue
        where = "the Mac has not built it" if view else "the Mac is unreachable"
        found[f"stalled:{version}"] = f"Release {version} has waited {waited:.0f}h for its Mac build: {where}. PC and Android are published; the Mac feed waits."
    return found


def thread_is_free(thread: str) -> bool:
    """A message to a thread with an open question or approval is taken as its answer, so only a readable, free thread gets one."""
    try:
        proc = subprocess.run(["t3", "thread", "show", "--json", "--messages", "0", thread], text=True, capture_output=True, timeout=60)
        return proc.returncode == 0 and int(json.loads(proc.stdout)["thread"]["pendingRequestCount"]) == 0
    except (subprocess.TimeoutExpired, OSError, ValueError, KeyError, TypeError):
        return False


def send(thread: str, message: str) -> bool:
    # Not recorded when held: every tick works out what is wrong from the Mac and the feed again, so nothing is lost by waiting.
    if not thread_is_free(thread):
        print("mac-alerts: the thread has an open request or cannot be read; holding the alert until the next tick", file=sys.stderr)
        return False
    try:
        proc = subprocess.run(["t3", "thread", "send", thread, message], text=True, capture_output=True, timeout=120)
    except (subprocess.TimeoutExpired, OSError) as error:
        print(f"mac-alerts: could not send ({error}); will retry next tick", file=sys.stderr)
        return False
    if proc.returncode != 0:
        print(f"mac-alerts: could not send ({proc.stderr.strip()[-200:]}); will retry next tick", file=sys.stderr)
    return proc.returncode == 0


MAC_FILES = ("latest-mac.yml", "t3-{v}-darwin-arm64.tar.gz", "T3-Code-{v}-arm64.zip")


def published_number() -> int:
    """The version the Mac feed's channel file points at (0 if none)."""
    try:
        match = re.search(r"^version: 0\.2\.(\d+)$", (root() / "feed/mac/latest-mac.yml").read_text(), re.M)
    except FileNotFoundError:
        return 0
    return int(match[1]) if match else 0


def signature_verifies(directory: Path) -> bool:
    """The release key signed this version's SHA256SUMS (the same check sign_release.py makes when it signs)."""
    public = os.environ.get("T3_RELEASE_PUBLIC")
    if public is None:
        from sign_release import PUBLIC as public
    with tempfile.TemporaryDirectory() as work:
        key = Path(work) / "public.der"
        key.write_bytes(base64.b64decode(public))
        proc = subprocess.run(["openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", str(key), "-keyform", "DER",
                               "-in", str(directory / "SHA256SUMS"), "-sigfile", str(directory / "SHA256SUMS.sig")],
                              capture_output=True)
    return proc.returncode == 0


def verified_mac_release(directory: Path, version: str) -> bool:
    """True only for a signed manifest whose digests match the Mac artifacts actually in the feed, for exactly this version."""
    try:
        if not signature_verifies(directory):
            return False
        recorded = {line[66:]: line[:64] for line in (directory / "SHA256SUMS").read_text().splitlines() if len(line) > 66}
        for template in MAC_FILES:
            name = template.format(v=version)
            with (directory / name).open("rb") as stream:
                if name not in recorded or hashlib.file_digest(stream, "sha256").hexdigest() != recorded[name]:
                    return False
        return f"version: {version}" in (directory / "latest-mac.yml").read_text().splitlines()
    except (OSError, ValueError):
        return False


def upstream_tag(version: str) -> str | None:
    try:
        for release in json.loads((root() / "releases.json").read_text())["releases"]:
            if release.get("version") == version:
                return release.get("upstream_tag")
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def announce_published(thread: str, dry_run: bool = False) -> None:
    """Say, once per version and in order, that a Mac release is published and verified in the private feed."""
    state_path = root() / "mac-published.json"
    try:
        state = json.loads(state_path.read_text())
    except FileNotFoundError:
        state = {}
    latest = published_number()
    if "since" not in state:
        if "T3_MAC_PUBLISHED_SINCE" in os.environ:
            state["since"] = int(os.environ["T3_MAC_PUBLISHED_SINCE"].rsplit(".", 1)[-1])
        else:  # the oldest release the Mac has not published yet: nothing older is news
            waiting = [number(v) for v in feed_pending()]
            state["since"] = min(waiting) if waiting else latest + 1
        state.setdefault("announced", [])
        if not dry_run:
            write_json(state_path, state)
    for directory in sorted((root() / "feed/mac").glob("v0.2.*"), key=lambda p: number(p.name[1:])):
        version = directory.name[1:]
        if not re.fullmatch(r"v0\.2\.[1-9]\d*", directory.name) or not state["since"] <= number(version) <= latest or version in state["announced"]:
            continue
        if not verified_mac_release(directory, version):
            print(f"mac-alerts: {version} is in the Mac feed but does not verify; not announcing it", file=sys.stderr)
            continue
        tag = upstream_tag(version)
        text = f"[Mac release] published: {version} is live in the signed private feed for the Mac (/mac/, arm64 zip and tarball verified)" + (f", built on {tag}." if tag else ".")
        if dry_run:
            print(text)
        elif send(thread, text):
            state["announced"].append(version)
            write_json(state_path, state)
        else:
            break  # same order next tick


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def check(dry_run: bool = False, now: float | None = None) -> int:
    now = time.time() if now is None else now
    thread = os.environ.get("T3_ALERT_THREAD", THREAD)
    stall = float(os.environ.get("T3_ALERT_STALL_HOURS", "6"))
    remind = float(os.environ.get("T3_ALERT_REMIND_HOURS", "24")) * 3600
    state_path = root() / "mac-alerts.json"
    try:
        state = json.loads(state_path.read_text())
    except FileNotFoundError:
        state = {"open": {}}
    view = ask_mac()
    current = incidents(view, feed_pending(), now, stall)
    changed = False
    for fingerprint, message in current.items():
        record = state["open"].get(fingerprint)
        if record and now - record["last"] < remind:
            continue
        text = ("[Mac release] " if not record else "[Mac release, still open] ") + message
        if dry_run:
            print(text)
        elif send(thread, text):
            state["open"][fingerprint] = {"first": record["first"] if record else now, "last": now}
            changed = True
    if view is not None:  # only a Mac we could ask can say that something recovered
        for fingerprint in [f for f in state["open"] if f not in current]:
            text = f"[Mac release] recovered: {fingerprint.split(':', 1)[1]} is no longer failing or stalled ({fingerprint.split(':')[0]})."
            if dry_run:
                print(text)
            elif send(thread, text):
                del state["open"][fingerprint]
                changed = True
    if changed:
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, state_path)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["check", "published"])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    thread = os.environ.get("T3_ALERT_THREAD", THREAD)
    try:
        root().mkdir(parents=True, exist_ok=True)
        with (root() / "mac-alerts.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # a tick and a finishing drain never send the same news twice
            try:  # the feed-only good news first: it needs neither the Mac nor the rest of the check
                announce_published(thread, args.dry_run)
            except Exception as error:
                print(f"mac-alerts: published: {error}", file=sys.stderr)
            return check(args.dry_run) if args.command == "check" else 0
    except Exception as error:  # an alerting problem must never stop a release from being published
        print(f"mac-alerts: {error}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
