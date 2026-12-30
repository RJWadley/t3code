#!/usr/bin/env bash
set -euo pipefail
root="$HOME/.local/share/t3-personal"
export SSH_AUTH_SOCK="$HOME/.ssh/wsl2-ssh-agent.sock"
test -s "$root/feed/source.txt" || exit 0
version=$(awk '/^Version / {print $2}' "$root/feed/source.txt")
[[ "$version" =~ ^0\.2\.[0-9]+$ ]]
if grep -qsFx "version: $version" "$root/feed/mac/latest-mac.yml"; then exit 0; fi
remote="t3-fork/local-releases/$version"
ssh -o BatchMode=yes -o ConnectTimeout=6 robbie "test -s $remote/SHA256SUMS" || exit 0
newer() { [[ "$1" != "$2" && "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n 1)" == "$1" ]]; }
exec 9>"$root/mac.lock"
if ! flock -n 9; then
  # The newest signed version is built and waiting: a slow transfer of an older one must not block it.
  pulling=$(cat "$root/mac.pulling" 2>/dev/null || true)
  [[ "$pulling" =~ ^0\.2\.[0-9]+$ ]] && newer "$version" "$pulling" || exit 0
  pkill -f "local-releases/$pulling/" || true
  flock -w 60 9 || exit 0
fi
dir="$root/stage/$version/mac"
mkdir -p "$dir"
echo "$version" > "$root/mac.pulling"
# Staged release files never change, so a partial file resumes by appending after a checksum of what exists.
rsync --partial --append-verify -e 'ssh -o BatchMode=yes -o ConnectTimeout=12' -rt "robbie:$remote/" "$dir/"
python3 -B "$HOME/Projects/t3code-personal/scripts/personal-release/local_feed.py" "$version" --mac
