#!/usr/bin/env bash
# Pulls the newest built Mac release from the Mac and publishes it to the private feed.
# The timer runs this as a launcher: it starts the transfer as its own transient unit, one per
# version, and stops the unit of any older version. A timer cannot start a oneshot that is still
# running, so a long transfer inside the timer's own service would block every newer version.
set -euo pipefail
root="$HOME/.local/share/t3-personal"
prefix="${T3_PULL_UNIT_PREFIX:-t3-mac-pull}"
export SSH_AUTH_SOCK="$HOME/.ssh/wsl2-ssh-agent.sock"

if [[ "${1:-}" == --transfer ]]; then
  version="${2:?version}"
  [[ "$version" =~ ^0\.2\.[0-9]+$ ]]
  exec 9>"$root/mac.lock"
  flock -w 120 9
  remote="t3-fork/local-releases/$version"
  dir="$root/stage/$version/mac"
  mkdir -p "$dir"
  # Staged release files never change, so a partial file resumes by appending after a checksum of what exists.
  rsync --partial --append-verify -e 'ssh -o BatchMode=yes -o ConnectTimeout=12' -rt "robbie:$remote/" "$dir/"
  exec python3 -B "$HOME/Projects/t3code-personal/scripts/personal-release/local_feed.py" "$version" --mac
fi

test -s "$root/feed/source.txt" || exit 0
version=$(awk '/^Version / {print $2}' "$root/feed/source.txt")
[[ "$version" =~ ^0\.2\.[0-9]+$ ]]
if grep -qsFx "version: $version" "$root/feed/mac/latest-mac.yml"; then exit 0; fi
ssh -o BatchMode=yes -o ConnectTimeout=6 robbie "test -s t3-fork/local-releases/$version/SHA256SUMS" || exit 0

# The newest signed version is built and waiting: stop transfers of older ones.
while read -r unit _; do
  [[ -n "$unit" && "$unit" != "$prefix-$version.service" ]] && systemctl --user stop "$unit" || true
done < <(systemctl --user list-units --plain --no-legend --state=active,activating "$prefix-*.service")
systemctl --user is-active --quiet "$prefix-$version.service" && exit 0
exec systemd-run --user --quiet --collect --no-block --unit="$prefix-$version" \
  --property=Nice=10 --property=RuntimeMaxSec=6h \
  --setenv=HOME="$HOME" --setenv=PATH="$PATH" --setenv=GIT_TERMINAL_PROMPT=0 \
  /bin/bash "$(readlink -f "$0")" --transfer "$version"
