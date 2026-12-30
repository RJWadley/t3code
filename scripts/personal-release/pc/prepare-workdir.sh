#!/usr/bin/env bash
# Prepare a disposable repo root for build-pc.sh without touching the primary checkout.
#
#   prepare-workdir.sh <commit-sha> <workdir> [source-repo]
#
# Clones <source-repo> (default: the repo this script lives in) into <workdir>, checks out
# <commit-sha> detached (sparse, without the vendored .repos tree, like CI), copies .env from
# .env.example, overlays this repo's build-pc.sh and pc/ scripts (they are not in older
# commits), and installs the build dependencies. Dependency caches (the pnpm store and the
# Vite+ runtime) are shared across work dirs, so re-running is cheap.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=toolchain.sh
source "$here/toolchain.sh"

sha="${1:?usage: prepare-workdir.sh <commit-sha> <workdir> [source-repo]}"
workdir="${2:?usage: prepare-workdir.sh <commit-sha> <workdir> [source-repo]}"
source_repo="${3:-$(git -C "$here" rev-parse --show-toplevel)}"
overlay_from="$(cd "$here/../.." && pwd)/personal-release"

[[ "$sha" =~ ^[0-9a-f]{7,40}$ ]] || t3pc_die "commit must be a hex SHA"
workdir="$(mkdir -p "$(dirname "$workdir")" && cd "$(dirname "$workdir")" && pwd)/$(basename "$workdir")"

if [[ ! -d "$workdir/.git" ]]; then
  t3pc_log "Cloning $source_repo into $workdir"
  git clone --quiet --no-checkout --no-hardlinks "$source_repo" "$workdir"
fi
cd "$workdir"
git sparse-checkout set --no-cone '/*' '!/.repos/'
git -c checkout.workers=0 checkout --quiet --detach --force "$sha"
git reset --quiet --hard "$sha"
[[ "$(git rev-parse HEAD)" == "$(git rev-parse "$sha^{commit}")" ]] || t3pc_die "checkout is not at $sha"

cp -f .env.example .env
mkdir -p scripts/personal-release/pc
cp -f "$overlay_from/build-pc.sh" scripts/personal-release/build-pc.sh
cp -f "$overlay_from"/pc/* scripts/personal-release/pc/
chmod +x scripts/personal-release/build-pc.sh scripts/personal-release/pc/*.sh

t3pc_setup_toolchain "$workdir"
t3pc_log "Installing dependencies"
vp install --frozen-lockfile \
  --filter=t3... --filter=@t3tools/web... --filter=@t3tools/desktop... --filter=@t3tools/scripts...

printf '\nWork dir ready: %s (%s)\n' "$workdir" "$(git rev-parse --short HEAD)"
