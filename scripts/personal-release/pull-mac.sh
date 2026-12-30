#!/usr/bin/env bash
set -euo pipefail
root="$HOME/.local/share/t3-personal"
export SSH_AUTH_SOCK="$HOME/.ssh/wsl2-ssh-agent.sock"
exec 9>"$root/mac.lock"
flock -n 9 || exit 0
test -s "$root/feed/source.txt" || exit 0
version=$(awk '/^Version / {print $2}' "$root/feed/source.txt")
[[ "$version" =~ ^0\.2\.[0-9]+$ ]]
if grep -qsFx "version: $version" "$root/feed/mac/latest-mac.yml"; then exit 0; fi
remote="t3-fork/local-releases/$version"
ssh -o BatchMode=yes -o ConnectTimeout=6 robbie "test -s $remote/SHA256SUMS" || exit 0
dir="$root/stage/$version/mac"
mkdir -p "$dir"
rsync --partial -e 'ssh -o BatchMode=yes -o ConnectTimeout=12' -rt "robbie:$remote/" "$dir/"
python3 -B "$HOME/Projects/t3code-personal/scripts/personal-release/local_feed.py" "$version" --mac
