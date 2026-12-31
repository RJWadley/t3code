#!/usr/bin/env bash
# Release gate for a fork-sync candidate. Run from the root of a DISPOSABLE checkout of the candidate:
#   gate.sh <upstream-commit>
# Same checks nightly.sh runs before it builds: frozen install, then the changed-files check against
# the upstream commit the candidate integrates.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$HOME/.local/share/t3-personal"
export PATH="$root/bin:$HOME/.local/share/vite-plus/bin:$HOME/.local/share/pnpm/bin:$HOME/.cargo/bin:$HOME/.local/bin:$PATH"
export CI=1
upstream="${1:?upstream commit}"
# shellcheck source=pc/toolchain.sh
source "$here/pc/toolchain.sh"
cp .env.example .env
t3pc_setup_toolchain "$PWD"
vp install --frozen-lockfile
vp run check:changed "$upstream"
