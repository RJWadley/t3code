#!/usr/bin/env bash
# Pulls the Mac builds of the private releases from the Mac and publishes them to the private feed, IN ORDER.
#
# The Mac builds every release the feed lists (t3-local-fallback.sh), oldest first. This publishes them the same way: the
# pending versions are those the WSL feed holds that are newer than the newest Mac version already published, ascending,
# and the drain stops at the first one the Mac has not finished, so a later build never overtakes an earlier one and the
# Mac feed (which refuses to go backwards) never has to skip a release. The one exception is a release the Mac itself skipped
# (an older script, or a person's skip-versions): the Mac stages a later version only after every earlier one is staged or
# skipped, so once it holds a later one an earlier unbuilt one is never coming, and is bypassed. The timer launches the drain as its own transient
# unit, because a transfer can outlast many ticks, and a timer cannot start a oneshot that is still running.
set -euo pipefail
root="$HOME/.local/share/t3-personal"
prefix="${T3_PULL_UNIT_PREFIX:-t3-mac-pull}"
export SSH_AUTH_SOCK="$HOME/.ssh/wsl2-ssh-agent.sock"
ssh_opts=(-o BatchMode=yes -o ConnectTimeout=12)

# Versions the WSL feed holds (immutable v0.2.N directories), ascending.
feed_versions() {
  find "$root/feed" -maxdepth 1 -type d -name 'v0.2.*' -printf '%f\n' 2>/dev/null \
    | sed -n 's/^v0\.2\.\([1-9][0-9]*\)$/\1/p' | sort -n
}
# The newest Mac version already published to the private feed (0 if none).
published_mac() {
  local n
  n=$(sed -n 's/^version: 0\.2\.\([1-9][0-9]*\)$/\1/p' "$root/feed/mac/latest-mac.yml" 2>/dev/null | head -n 1)
  echo "${n:-0}"
}
# Versions still to publish: held by the feed, newer than the newest published Mac version, ascending.
pending() {
  local done n
  done=$(published_mac)
  while read -r n; do
    if [[ -n "$n" ]] && (( n > done )); then echo "$n"; fi
  done < <(feed_versions)
  return 0
}
# Version numbers the Mac has finished building (its staged directory has the signed checksums), one query. An unreachable
# Mac is simply "nothing built": nothing is changed and the next tick asks again.
mac_built() {
  ssh "${ssh_opts[@]}" robbie 'cd t3-fork/local-releases 2>/dev/null && for d in 0.2.*; do test -s "$d/SHA256SUMS" && echo "${d##*.}"; done' 2>/dev/null || true
}
# The oldest pending version the Mac has built. Pending versions before it that the Mac has not built are bypassed: see the header.
next_publishable() {
  local built n
  built=$(mac_built)
  while read -r n; do
    if [[ -n "$n" ]] && grep -qx "$n" <<<"$built"; then echo "$n"; return 0; fi
  done < <(pending)
  return 0
}

# Tell the Improvement Lead thread about a Mac build that failed or has waited too long (deduplicated; see mac_alerts.py). It is best
# effort and must never hold up a release; T3_MAC_ALERTS=0 turns it off.
if [[ "${1:-}" != --drain && "${1:-}" != --status && "${T3_MAC_ALERTS:-1}" != 0 ]]; then
  python3 -B "$(dirname "$(readlink -f "$0")")/mac_alerts.py" check || true
fi

if [[ "${1:-}" == --status ]]; then
  echo "published mac version: 0.2.$(published_mac)"
  echo "pending: $(pending | sed 's/^/0.2./' | tr '\n' ' ')"
  echo "mac has built: $(mac_built | sed 's/^/0.2./' | tr '\n' ' ')"
  n=$(next_publishable)
  echo "next to publish: ${n:+0.2.$n}"
  exit 0
fi

if [[ "${1:-}" == --drain ]]; then
  exec 9>"$root/mac.lock"
  flock -w 7200 9
  while true; do
    n=$(next_publishable)
    [[ -n "$n" ]] || exit 0 # nothing built beyond what is published; an unbuilt release is waited for, never overtaken
    version="0.2.$n"
    remote="t3-fork/local-releases/$version"
    dir="$root/stage/$version/mac"
    mkdir -p "$dir"
    # Staged release files never change, so a partial file resumes by appending after a checksum of what exists.
    rsync --partial --append-verify -e 'ssh -o BatchMode=yes -o ConnectTimeout=12' -rt "robbie:$remote/" "$dir/"
    python3 -B "$HOME/Projects/t3code-personal/scripts/personal-release/local_feed.py" "$version" --mac
    [[ "$(published_mac)" == "$n" ]] || { echo "pull-mac: $version did not publish" >&2; exit 1; }
    # Good news too, once per version (deduplicated and ordered; see mac_alerts.py). Best effort: a failed send is retried by the next tick.
    if [[ "${T3_MAC_ALERTS:-1}" != 0 ]]; then python3 -B "$(dirname "$(readlink -f "$0")")/mac_alerts.py" published || true; fi
  done
fi

[[ -n "$(next_publishable)" ]] || exit 0
# One drain at a time. Any pull unit still running (this scheme's, or one started by the earlier per-version scheme) finishes first.
if systemctl --user list-units --plain --no-legend --state=active,activating "$prefix-*.service" | grep -q .; then exit 0; fi
exec systemd-run --user --quiet --collect --no-block --unit="$prefix-drain" \
  --property=Nice=10 --property=RuntimeMaxSec=6h \
  --setenv=HOME="$HOME" --setenv=PATH="$PATH" --setenv=GIT_TERMINAL_PROMPT=0 \
  /bin/bash "$(readlink -f "$0")" --drain
