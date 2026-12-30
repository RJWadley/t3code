#!/usr/bin/env bash
# Build the personal fork's Linux server and Windows server + desktop app on a Linux/WSL host.
#
#   T3_PERSONAL_FEED_URL=https://host/ scripts/personal-release/build-pc.sh <version> <absolute-output-dir>
#
# Run it from the root of a DISPOSABLE checkout that already has its dependencies installed and a
# root .env copied from .env.example (scripts/personal-release/pc/prepare-workdir.sh makes one).
# It rewrites tracked source in that checkout, so never run it in your working copy.
#
# Output (flat, at the root of <output-dir>):
#   t3-<version>-linux-x64.tar.gz       Linux server (also the Windows app's WSL runtime)
#   t3-<version>-win32-x64.zip          Windows server
#   T3-Personal-<version>-win-x64.zip   contents of win-unpacked at the zip root (in-app updater)
#   T3-Code-<version>-x64.exe(.blockmap) NSIS installer and blockmap that latest.yml points at
#   latest.yml                          electron-builder's Windows manifest
#   latest-linux.yml                    `version: <version>`
#
# Mirrors .github/workflows/personal-build.yml (bundle, linux_cli, desktop win, verify_windows).
#
# Environment:
#   T3_PERSONAL_FEED_URL   required; the personal release feed, baked into the server and the app
#                          in place of the GitHub URL. Kept out of git: it is only in this env.
#   T3_PC_RM_LINUX / T3_PC_RM_WIN   resource monitor binaries to reuse instead of compiling.
#                          Default: newest installed ~/.t3/runtime and /mnt/c/Users/*/.t3/runtime
#                          copy, else the copy kept in T3_PC_RM_CACHE by the last good build.
#   T3_PC_RM_CACHE         default ~/.cache/t3-personal-build/resource-monitor
#   T3_PC_TOOLS            one-off tool cache (patchelf venv)
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=pc/toolchain.sh
source "$here/pc/toolchain.sh"

[[ $# -eq 2 ]] || t3pc_die "usage: build-pc.sh <version> <absolute-output-dir>"
VERSION="$1"
OUTPUT_DIR="$2"
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || t3pc_die "version must be a stable X.Y.Z version"
[[ "$OUTPUT_DIR" == /* ]] || t3pc_die "output dir must be an absolute path"
: "${T3_PERSONAL_FEED_URL:?T3_PERSONAL_FEED_URL must be set to the personal release feed URL}"
FEED="$T3_PERSONAL_FEED_URL"
[[ "$FEED" == https://* ]] || t3pc_die "T3_PERSONAL_FEED_URL must be an https:// URL"
[[ "$FEED" == */ ]] || FEED="$FEED/"
OLD_FEED='https://github.com/RJWadley/t3code/releases/latest/download/'

REPO_ROOT="$(pwd)"
[[ -f package.json && -f pnpm-workspace.yaml && -d node_modules ]] \
  || t3pc_die "run from a repo root with dependencies installed ($REPO_ROOT)"
[[ -f .env ]] || t3pc_die "root .env is missing (cp .env.example .env)"

t3pc_setup_toolchain "$REPO_ROOT"
t3pc_require_wsl_interop   # the Windows checks and resource monitor start .exe files
NODE_VERSION="$(node -p 'process.versions.node')"
ARCH=x64
WORK="$REPO_ROOT/.pc-build"
RELEASE_CLI="$REPO_ROOT/release-cli"
RELEASE="$REPO_ROOT/release"
rm -rf "$WORK" "$RELEASE_CLI" "$RELEASE"
mkdir -p "$WORK/verify" "$WORK/cli-rm/linux-x64" "$WORK/cli-rm/win32-x64"
# electron-builder's server.asar unpacking matches globs against the absolute stage path and
# silently unpacks nothing when a path segment starts with a dot (~/.cache, ./.work), so the
# stage goes under a plain directory.
STAGE_TMP="${T3_PC_STAGE_TMPDIR:-/tmp/t3-personal-stage}"
[[ "$STAGE_TMP" == /* && "$STAGE_TMP" != */.* ]] \
  || t3pc_die "T3_PC_STAGE_TMPDIR must be an absolute path without dot-prefixed segments"
rm -rf "$STAGE_TMP"
mkdir -p "$STAGE_TMP"
export TMPDIR="$STAGE_TMP"

# The build is unsigned and personal; never inherit signing credentials from the shell.
unset CSC_LINK CSC_KEY_PASSWORD APPLE_API_KEY APPLE_API_KEY_ID APPLE_API_ISSUER APPLE_TEAM_ID \
  MACOS_PROVISIONING_PROFILE T3CODE_CLI_MAC_SIGN_IDENTITY AZURE_TENANT_ID AZURE_CLIENT_ID \
  AZURE_CLIENT_SECRET AZURE_TRUSTED_SIGNING_ENDPOINT AZURE_TRUSTED_SIGNING_ACCOUNT_NAME \
  AZURE_TRUSTED_SIGNING_CERTIFICATE_PROFILE_NAME AZURE_TRUSTED_SIGNING_PUBLISHER_NAME T3CODE_JSIGN

# --- Stock T3 Connect config (public identifiers) from the root .env, as the workflow reads
# .env.example. -----------------------------------------------------------------------------
env_value() { sed -n "s|^T3CODE_$1=||p" .env | tail -n 1; }
missing=()
for key in CLERK_PUBLISHABLE_KEY CLERK_JWT_TEMPLATE CLERK_CLI_OAUTH_CLIENT_ID RELAY_URL; do
  value="$(env_value "$key")"
  [[ -n "$value" ]] || missing+=("$key")
  export "T3CODE_$key=$value"
done
(( ${#missing[@]} == 0 )) || t3pc_die ".env is missing T3 Connect values: ${missing[*]}"
[[ "$T3CODE_RELAY_URL" == https://* ]] || t3pc_die ".env RELAY_URL must be https"
export T3CODE_TELEMETRY_CHANNEL=dev   # builds outside pingdotgg/t3code report "dev" telemetry

# --- Point the baked-in update feed at the personal feed. -----------------------------------
t3pc_log "Patching the personal release feed URL"
FEED_SOURCES=(packages/shared/src/cliRelease.ts apps/desktop/src/updates/personalUpdate.ts)
for file in "${FEED_SOURCES[@]}"; do
  if grep -qF -- "$OLD_FEED" "$file"; then
    OLD="$OLD_FEED" NEW="$FEED" perl -0pi -e 's/\Q$ENV{OLD}\E/$ENV{NEW}/g' "$file"
  fi
  grep -qF -- "$FEED" "$file" || t3pc_die "$file does not contain the feed URL after patching"
  ! grep -qF -- "$OLD_FEED" "$file" || t3pc_die "$file still contains the GitHub feed URL"
done

# Fails unless the personal feed is somewhere under <dir> and the GitHub feed nowhere.
assert_feed() {
  local label="$1"; shift
  if ! grep -rlaF -- "$FEED" "$@" >/dev/null 2>&1; then t3pc_die "$label: personal feed URL not found"; fi
  if grep -rlaF -- "$OLD_FEED" "$@" >/dev/null 2>&1; then t3pc_die "$label: still contains the GitHub feed URL"; fi
  printf 'feed ok: %s\n' "$label" >&2
}

# --- Resource monitors: reuse installed binaries rather than compiling Rust. -----------------
# Order: explicit override, then the newest installed runtime (a freshly updated install carries
# the monitor that matches current servers), then the copy kept from the last successful build,
# so the build survives old runtime versions being pruned. Each hit refreshes that copy.
RM_CACHE="${T3_PC_RM_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/t3-personal-build/resource-monitor}"
newest_installed() { # <glob-for-binaries>; prints the highest-versioned match
  local f
  for f in $1; do [[ -f "$f" ]] && printf '%s\n' "$f"; done \
    | awk -F/ '{ for (i = 1; i <= NF; i++) if ($i == "versions") print $(i + 1) "\t" $0 }' \
    | sort -t$'\t' -k1,1V | tail -n 1 | cut -f2-
}
first_file() { local f; for f in "$@"; do [[ -n "$f" && -f "$f" ]] && { printf '%s' "$f"; return 0; }; done; return 1; }
shopt -s nullglob
RM_LINUX="$(first_file "${T3_PC_RM_LINUX:-}" \
  "$(newest_installed "$HOME/.t3/runtime/versions/*/resource-monitor/linux-x64/t3-resource-monitor")" \
  "$RM_CACHE/linux-x64/t3-resource-monitor")" \
  || t3pc_die "no Linux resource monitor found (set T3_PC_RM_LINUX)"
RM_WIN="$(first_file "${T3_PC_RM_WIN:-}" \
  "$(newest_installed "/mnt/c/Users/*/.t3/runtime/versions/*/resource-monitor/win32-x64/t3-resource-monitor.exe")" \
  "$RM_CACHE/win32-x64/t3-resource-monitor.exe")" \
  || t3pc_die "no Windows resource monitor found (set T3_PC_RM_WIN)"
shopt -u nullglob

LINUX_RUST=x86_64-unknown-linux-gnu
WIN_RUST=x86_64-pc-windows-msvc
mkdir -p "native/resource-monitor/target/$LINUX_RUST/release" "native/resource-monitor/target/$WIN_RUST/release"
cp -f "$RM_LINUX" "native/resource-monitor/target/$LINUX_RUST/release/t3-resource-monitor"
cp -f "$RM_WIN" "native/resource-monitor/target/$WIN_RUST/release/t3-resource-monitor.exe"
chmod +x "native/resource-monitor/target/$LINUX_RUST/release/t3-resource-monitor"
cp -f "$RM_LINUX" "$WORK/cli-rm/linux-x64/t3-resource-monitor"
cp -f "$RM_WIN" "$WORK/cli-rm/win32-x64/t3-resource-monitor.exe"
chmod +x "$WORK/cli-rm/linux-x64/t3-resource-monitor"
node "$here/pc/rm-hello.mjs" "$WORK/cli-rm/linux-x64/t3-resource-monitor" x86_64
node "$here/pc/rm-hello.mjs" "$WORK/cli-rm/win32-x64/t3-resource-monitor.exe" x86_64
# Both start and say hello: keep them as the fallback for the next build.
mkdir -p "$RM_CACHE/linux-x64" "$RM_CACHE/win32-x64"
[[ "$RM_LINUX" -ef "$RM_CACHE/linux-x64/t3-resource-monitor" ]] \
  || cp -f "$RM_LINUX" "$RM_CACHE/linux-x64/t3-resource-monitor"
[[ "$RM_WIN" -ef "$RM_CACHE/win32-x64/t3-resource-monitor.exe" ]] \
  || cp -f "$RM_WIN" "$RM_CACHE/win32-x64/t3-resource-monitor.exe"

# --- Version, JS bundle. ----------------------------------------------------------------------
t3pc_log "Aligning package versions to $VERSION"
node scripts/update-release-package-versions.ts "$VERSION"

t3pc_log "Building the JS bundle"
vp run build:desktop:bundle
assert_feed "JS bundle" apps/server/dist apps/desktop/dist-electron

# --- Linux server archive (also the Windows app's WSL runtime). -------------------------------
t3pc_log "Linux x64 server"
node scripts/apply-web-brand-assets.ts production apps/server/dist/client
node apps/server/scripts/cli.ts build-exe --verbose
node scripts/build-cli-archive.ts --platform linux --arch "$ARCH" --version "$VERSION" \
  --resource-monitor-dir "$WORK/cli-rm" --output-dir "$RELEASE_CLI"
LINUX_ARCHIVE="$RELEASE_CLI/t3-$VERSION-linux-x64.tar.gz"
node scripts/smoke-cli-archive.ts --archive "$LINUX_ARCHIVE" --expect-version "$VERSION"

# --- Windows server archive. --------------------------------------------------------------------
t3pc_log "Windows x64 server"
# tsdown downloads the target Node with one unretried fetch; seed its cache with a checksummed,
# retried copy unless a working one is already there.
tsdown_node="${XDG_CACHE_HOME:-$HOME/.cache}/tsdown/node/v$NODE_VERSION/win-$ARCH/node.exe"
[[ ! -f "$tsdown_node" ]] || chmod +x "$tsdown_node"   # WSL interop only runs .exe files with the exec bit
if [[ ! -s "$tsdown_node" ]] || [[ "$("$tsdown_node" --version 2>/dev/null | tr -d '\r')" != "v$NODE_VERSION" ]]; then
  name="node-v$NODE_VERSION-win-$ARCH"
  dl="$WORK/node-download"
  mkdir -p "$dl" "$(dirname "$tsdown_node")"
  fetch=(curl -fsSL --retry 5 --retry-all-errors --connect-timeout 10 --speed-limit 102400 --speed-time 30)
  "${fetch[@]}" -o "$dl/$name.zip" "https://nodejs.org/dist/v$NODE_VERSION/$name.zip"
  "${fetch[@]}" -o "$dl/SHASUMS256.txt" "https://nodejs.org/dist/v$NODE_VERSION/SHASUMS256.txt"
  (cd "$dl" && grep " $name.zip\$" SHASUMS256.txt | sha256sum -c -)
  unzip -p "$dl/$name.zip" "$name/node.exe" > "$tsdown_node"
  chmod +x "$tsdown_node"
fi
node apps/server/scripts/cli.ts build-exe --verbose --target "win-$ARCH"
node scripts/build-cli-archive.ts --platform win --arch "$ARCH" --version "$VERSION" \
  --resource-monitor-dir "$WORK/cli-rm" --output-dir "$RELEASE_CLI"
WIN_CLI_ARCHIVE="$RELEASE_CLI/t3-$VERSION-win32-x64.zip"

# --- Windows desktop app (unsigned), with the Linux server as its WSL runtime. -----------------
t3pc_log "Windows x64 desktop"
T3CODE_DESKTOP_REUSE_RESOURCE_MONITOR=true \
T3CODE_DESKTOP_UPDATE_REPOSITORY=RJWadley/t3code \
  vp run dist:desktop:artifact \
    --platform win --target nsis --arch "$ARCH" --build-version "$VERSION" \
    --skip-build --verbose --wsl-runtime "$LINUX_ARCHIVE" --keep-stage

shopt -s nullglob
stages=("$TMPDIR"/t3code-desktop-win-stage-*/app/dist/win-unpacked)
(( ${#stages[@]} == 1 )) || t3pc_die "expected one win-unpacked stage, found ${#stages[@]}"
UNPACKED="${stages[0]}"
test -s "$UNPACKED/resources/app-update.yml"
grep -Eq '^owner: RJWadley$' "$UNPACKED/resources/app-update.yml" \
  || t3pc_die "app-update.yml does not point at RJWadley"

DESKTOP_ZIP="$RELEASE/T3-Personal-$VERSION-win-x64.zip"
# The in-app updater replaces a per-user installation from this zip without running NSIS.
(cd "$UNPACKED" && zip -q -r -X "$DESKTOP_ZIP" .)

for name in "T3-Code-$VERSION-x64.exe" "T3-Code-$VERSION-x64.exe.blockmap" latest.yml; do
  [[ -s "$RELEASE/$name" ]] || t3pc_die "electron-builder did not produce $name"
done
grep -qx "version: $VERSION" "$RELEASE/latest.yml" || t3pc_die "latest.yml does not declare version $VERSION"
printf 'version: %s\n' "$VERSION" > "$RELEASE/latest-linux.yml"

# --- Verify the shipped archives. ---------------------------------------------------------------
t3pc_log "Verifying archives"
extract="$WORK/extract"
mkdir -p "$extract/linux" "$extract/win-cli" "$extract/desktop-zip"
tar -xzf "$LINUX_ARCHIVE" -C "$extract/linux"
unzip -q "$WIN_CLI_ARCHIVE" -d "$extract/win-cli"
unzip -q "$DESKTOP_ZIP" -d "$extract/desktop-zip"
assert_feed "linux server archive" "$extract/linux"
assert_feed "windows server archive" "$extract/win-cli"
assert_feed "windows desktop app" "$extract/desktop-zip"
[[ -f "$extract/desktop-zip/resources/wsl-runtime.tar.gz" ]] || t3pc_die "desktop zip has no WSL runtime"
[[ -f "$extract/desktop-zip/resources/resource-monitor/t3-resource-monitor.exe" ]] \
  || t3pc_die "desktop zip has no resource monitor"

# Windows checks run on the Windows host through WSL interop, with the same node.exe tsdown
# embedded (so no second Node is needed). They are what verify_windows does in CI.
command -v wslpath >/dev/null || t3pc_die "wslpath missing: the Windows checks need WSL interop"
winpath() { wslpath -w "$1"; }
banner="import{createRequire as __cr}from'node:module';const require=__cr(import.meta.url);"
esbuild=scripts/node_modules/.bin/esbuild
"$esbuild" scripts/verify-windows-desktop-artifact.ts --bundle --platform=node --format=esm \
  --target=node24 --define:import.meta.main=false --banner:js="$banner" \
  --outfile="$WORK/verify/verify-windows-desktop-artifact.mjs" --log-level=warning
"$esbuild" scripts/smoke-cli-archive.ts --bundle --platform=node --format=esm \
  --target=node24 --banner:js="$banner" --outfile="$WORK/verify/smoke-cli-archive.mjs" --log-level=warning
"$tsdown_node" "$(winpath "$WORK/verify/verify-windows-desktop-artifact.mjs")" \
  --app-dir "$(winpath "$extract/desktop-zip")" --arch "$ARCH" --build-version "$VERSION" --verbose
"$tsdown_node" "$(winpath "$WORK/verify/smoke-cli-archive.mjs")" \
  --archive "$(winpath "$WIN_CLI_ARCHIVE")" --expect-version "$VERSION"
"$tsdown_node" "$here/pc/rm-hello.mjs" \
  "$(winpath "$extract/desktop-zip/resources/resource-monitor/t3-resource-monitor.exe")" x86_64

# --- Publish to the output dir. -------------------------------------------------------------------
t3pc_log "Writing $OUTPUT_DIR"
mkdir -p "$OUTPUT_DIR"
for src in "$LINUX_ARCHIVE" "$WIN_CLI_ARCHIVE" "$DESKTOP_ZIP" \
  "$RELEASE/T3-Code-$VERSION-x64.exe" "$RELEASE/T3-Code-$VERSION-x64.exe.blockmap" \
  "$RELEASE/latest.yml" "$RELEASE/latest-linux.yml"; do
  cp -f "$src" "$OUTPUT_DIR/.$(basename "$src").partial"
  mv -f "$OUTPUT_DIR/.$(basename "$src").partial" "$OUTPUT_DIR/$(basename "$src")"
done
(cd "$OUTPUT_DIR" && ls -la && sha256sum -- t3-"$VERSION"-* T3-*-"$VERSION"-* latest*.yml)

rm -rf "$STAGE_TMP" "$WORK/extract"
t3pc_log "Done: $VERSION"
