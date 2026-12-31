#!/usr/bin/env bash
# Timer entry point for fork_sync.py (see its docstring). The channel is mandatory and never defaulted:
#   sync-upstream.sh <channel> [fork_sync.py run options...]
# A scheduled unit passes e.g.:  sync-upstream.sh nightly --push --build
set -euo pipefail
export PATH="$HOME/.local/share/t3-personal/bin:$HOME/.local/bin:$PATH"
export SSH_AUTH_SOCK="${SSH_AUTH_SOCK:-$HOME/.ssh/wsl2-ssh-agent.sock}"
export GIT_TERMINAL_PROMPT=0
channel="${1:?usage: sync-upstream.sh <nightly|stable|play-alpha> [options]}"
shift
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Exit 75 (another run is active) is not a failure worth a red unit.
python3 -B "$here/fork_sync.py" run --channel "$channel" "$@" || {
  code=$?
  [[ "$code" == 75 ]] && exit 0
  exit "$code"
}
