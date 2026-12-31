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

Environment: T3_ALERT_THREAD (default: the Improvement Lead thread), T3_ALERT_STALL_HOURS (6), T3_ALERT_REMIND_HOURS (24).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

THREAD = "thread:import:0c4b4354d9fc562feaa8f26b77ab8fb9"
def root() -> Path:
    return Path(os.environ["HOME"]) / ".local/share/t3-personal"


REMOTE = r"""
S=$HOME/t3-fork/local-fallback
echo OK
for f in $S/failed-*; do [ -e "$f" ] || continue; v=${f##*/failed-}; echo "FAILED $v $(stat -f %m "$f")"; tail -n 8 "$S/build-$v.log" 2>/dev/null | sed "s/^/LOG $v /"; done
[ -f $S/skip-versions ] && sed "s/^/SKIP /" $S/skip-versions
for d in $HOME/t3-fork/local-releases/0.2.*; do [ -s "$d/SHA256SUMS" ] && echo "BUILT ${d##*/}"; done
exit 0
"""


def number(version: str) -> int:
    return int(version.rsplit(".", 1)[1])


def ask_mac() -> dict | None:
    """The Mac's view, or None when it cannot be reached (which is not, by itself, a failure)."""
    proc = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12", "robbie", REMOTE], text=True, capture_output=True)
    if proc.returncode != 0 or not proc.stdout.startswith("OK"):
        return None
    view = {"failed": {}, "log": {}, "skip": set(), "built": set()}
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
    for version, published in pending.items():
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
    parser.add_argument("command", choices=["check"])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        return check(args.dry_run)
    except Exception as error:  # an alerting problem must never stop a release from being published
        print(f"mac-alerts: {error}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
