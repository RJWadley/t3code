#!/bin/bash
# Independent Mac build fallback for the personal T3 fork. Targets macOS /bin/bash 3.2.
#
# Reads the signed source description from the personal feed (T3_PERSONAL_FEED_URL),
# verifies source.txt and rebase.patch against the Ed25519-signed SHA256SUMS, rebuilds
# the exact source tree on this Apple Silicon Mac, and stages the result in
#
#   ~/t3-fork/local-releases/<version>/
#       latest-mac.yml  t3-<version>-darwin-arm64.tar.gz  T3-Code-<version>-arm64.zip  SHA256SUMS
#
# It never installs, serves or publishes anything. Delivery is manual. The build mirrors
# .github/workflows/personal-build.yml (desktop job, macOS arm64, unsigned => ad hoc),
# except that the two baked-in update feed URLs point at "<feed>mac/" in the disposable
# source, so the built app and CLI update from the feed.
#
# Feed layout: <feed>{SHA256SUMS,SHA256SUMS.sig,source.txt} for the latest source and
# <feed>v0.2.N/{SHA256SUMS,SHA256SUMS.sig,source.txt,rebase.patch}, immutable.
# source.txt is exactly: "Fork <sha>\nUpstream <sha>\nTree <sha>\nVersion 0.2.N\n".
#
# Usage: t3-local-fallback.sh [run] [--force] [--version 0.2.N] | check | --help
#   run      check the feed and build every version it publishes that is newer than the newest
#            staged one, oldest first (default). The feed's signed versions.txt lists them, so a
#            release published between two checks, or while this Mac was off, is still built, in
#            order, and nothing is built twice or below what is staged. A failed version holds the
#            later ones back (retried after 6 hours). At most T3_FALLBACK_MAX_PER_RUN (default 3)
#            per run. A feed without the index, or nothing staged yet, builds only the latest.
#            Throttled to one check per 25 minutes.
#   --force  ignore both throttles and the low-battery skip.
#   check    print the feed's version and whether it is staged. Builds nothing.
#
# Environment:
#   T3_PERSONAL_FEED_URL   https feed base URL with a trailing slash. If unset, the first
#                          line of ~/t3-fork/local-fallback/feed-url is used. Never
#                          committed to git.
#   T3_FALLBACK_ROOT       default ~/t3-fork
#   T3_FALLBACK_KEEP=1     keep the disposable checkout after the run.
#   T3_FALLBACK_FETCH_ATTEMPTS / _FETCH_DELAY  source fetch retries (default 4, 20s apart).
#   The fork's objects are cached in ~/t3-fork/local-fallback/source.git, so each new version
#   fetches only its delta. A bare seed.git there (holding the commit) skips a big first fetch.
#   T3_FALLBACK_LAUNCH_CHECK=1  also launch the packaged app once (opens a window).
set -euo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VERIFY="$SELF_DIR/verify_release.mjs"

ROOT="${T3_FALLBACK_ROOT:-$HOME/t3-fork}"
TOOLS="$ROOT/tools"
RELEASES="$ROOT/local-releases"
WORK="$ROOT/local-build"
STATE="$ROOT/local-fallback"
NODE="$TOOLS/node/bin/node"

SOURCE_CACHE="$STATE/source.git"
FETCH_ATTEMPTS="${T3_FALLBACK_FETCH_ATTEMPTS:-4}"
FETCH_DELAY="${T3_FALLBACK_FETCH_DELAY:-20}"
CHECK_INTERVAL=1500   # seconds between feed checks
RETRY_INTERVAL=21600  # seconds before retrying a failed version

# The fork SHA is covered by the signed tree hash, so the git source needs no trust.
GIT_URL="${T3_FALLBACK_GIT_URL:-https://github.com/RJWadley/t3code.git}"
REPO="RJWadley/t3code"
# The literal both update clients ship with; replaced in the disposable source only.
GITHUB_FEED="https://github.com/RJWadley/t3code/releases/latest/download/"
FEED_PATCH_FILES=("packages/shared/src/cliRelease.ts" "apps/desktop/src/updates/personalUpdate.ts")

TEST=0
if [[ "${T3_FALLBACK_TEST:-}" == 1 ]]; then
  TEST=1
  NODE="${T3_FALLBACK_NODE:-$NODE}"
fi

log() { printf '%s %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }
now() { date +%s; }
# GNU stat -f means "filesystem", so try -c first (BSD stat rejects it and falls through).
mtime() { stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null || echo 0; }
younger_than() { [[ -e "$1" ]] && (( $(now) - $(mtime "$1") < $2 )); } # file seconds

sum256() { if command -v sha256sum >/dev/null 2>&1; then sha256sum -- "$@"; else shasum -a 256 -- "$@"; fi; }
check256() { if command -v sha256sum >/dev/null 2>&1; then sha256sum --check --strict "$1"; else shasum -a 256 --check --strict "$1"; fi; }

# ---------------------------------------------------------------------------
# Feed
# ---------------------------------------------------------------------------
FEED=""
resolve_feed() {
  FEED="${T3_PERSONAL_FEED_URL:-}"
  if [[ -z "$FEED" && -f "$STATE/feed-url" ]]; then FEED="$(head -n 1 "$STATE/feed-url")"; fi
  [[ -n "$FEED" ]] || die "T3_PERSONAL_FEED_URL is not set (and $STATE/feed-url is missing)."
  if [[ "$TEST" == 1 ]]; then
    [[ "$FEED" =~ ^https?://[A-Za-z0-9._:-]+(/[A-Za-z0-9._~/-]*)?/$ ]] || die "Invalid feed URL"
  else
    [[ "$FEED" =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~/-]*)?/$ ]] \
      || die "T3_PERSONAL_FEED_URL must be an https URL with a trailing slash."
  fi
}

fetch() { # url dest
  if [[ "$TEST" == 1 ]]; then
    curl --fail --silent --show-error --location --connect-timeout 5 --max-time 60 -o "$2" "$1"
  else
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
      --retry 3 --retry-delay 5 --retry-all-errors --connect-timeout 20 --max-time 900 \
      --max-filesize 300000000 -o "$2" "$1"
  fi
}

# ---------------------------------------------------------------------------
# Lock and cleanup
# ---------------------------------------------------------------------------
LOCK="$STATE/lock"
HAVE_LOCK=0
BUILD_DIR=""
acquire_lock() {
  mkdir -p "$STATE"
  if ! mkdir "$LOCK" 2>/dev/null; then
    local pid
    pid="$(cat "$LOCK/pid" 2>/dev/null || true)"
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      log "Another run is active (pid $pid); exiting."
      exit 0
    fi
    rm -rf "$LOCK"
    mkdir "$LOCK" || die "Could not take the lock"
  fi
  echo $$ > "$LOCK/pid"
  HAVE_LOCK=1
}

cleanup() {
  if [[ -n "$BUILD_DIR" && "${T3_FALLBACK_KEEP:-}" != 1 ]]; then rm -rf "$BUILD_DIR"; fi
  if [[ "$HAVE_LOCK" == 1 ]]; then rm -rf "$LOCK"; fi
}

# ---------------------------------------------------------------------------
# Verification and source reconstruction
# ---------------------------------------------------------------------------
FORK="" TREE="" VERSION=""
parse_verified() { # output of verify_release.mjs
  VERSION="$(sed -n 's/^version=//p' <<<"$1")"
  FORK="$(sed -n 's/^fork=//p' <<<"$1")"
  TREE="$(sed -n 's/^tree=//p' <<<"$1")"
  VERSIONS="$(sed -n 's/^versions=//p' <<<"$1")" # comma separated, ascending; empty when the feed has no signed index
  [[ "$VERSION" =~ ^0\.2\.[1-9][0-9]*$ && "$FORK" =~ ^[0-9a-f]{40}$ && "$TREE" =~ ^[0-9a-f]{40}$ ]] \
    || die "Bad verified source fields"
}

# Keeps the fork's objects between builds, so a new version fetches only what changed
# instead of the whole tree over a slow link. Objects here are untrusted: the signed tree
# hash is still checked after the patch is applied.
update_source_cache() { # fork
  local fork="$1" cache="$SOURCE_CACHE" attempt=1
  export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
  if [[ ! -d "$cache/objects" ]]; then
    git init --quiet --bare "$cache"
    git -C "$cache" config uploadpack.allowAnySHA1InWant true
  fi
  if git -C "$cache" cat-file -e "$fork^{commit}" 2>/dev/null; then
    git -C "$cache" update-ref refs/cache/last "$fork"
    return 0
  fi
  # An optional local seed (a bare repo holding the commit) avoids the first big download.
  if [[ -d "$STATE/seed.git" ]]; then
    git -C "$cache" fetch --quiet --no-tags --depth=1 "$STATE/seed.git" "$fork" 2>/dev/null || true
    if git -C "$cache" cat-file -e "$fork^{commit}" 2>/dev/null; then
      git -C "$cache" update-ref refs/cache/last "$fork"
      return 0
    fi
  fi
  while ! git -C "$cache" -c http.version=HTTP/1.1 -c http.lowSpeedLimit=20000 -c http.lowSpeedTime=60 \
      fetch --quiet --no-tags --depth=1 "$GIT_URL" "$fork"; do
    (( attempt < FETCH_ATTEMPTS )) || die "Could not fetch $fork after $attempt attempts"
    log "Fetch attempt $attempt failed; retrying in ${FETCH_DELAY}s."
    attempt=$((attempt + 1))
    sleep "$FETCH_DELAY"
  done
  [[ "$(git -C "$cache" rev-parse 'FETCH_HEAD^{commit}')" == "$fork" ]] || die "Fetched commit is not $fork"
  # The previous tip lets the next fetch negotiate and skip everything already here.
  git -C "$cache" update-ref refs/cache/last "$fork"
  git -C "$cache" gc --auto --quiet || true
}

# Mirrors the personal-build checkout plus .github/actions/personal-source.
reconstruct_tree() { # checkout patch fork tree
  local checkout="$1" patch="$2" fork="$3" tree="$4"
  mkdir -p "$checkout"
  (
    set -e
    update_source_cache "$fork"
    cd "$checkout"
    export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
    git init --quiet .
    git config core.hooksPath /dev/null
    git remote add origin "$SOURCE_CACHE"
    git fetch --quiet --no-tags --depth=1 origin "$fork"
    [[ "$(git rev-parse 'FETCH_HEAD^{commit}')" == "$fork" ]] || die "Fetched commit is not $fork"
    git sparse-checkout set --no-cone '/*' '!/.repos/'
    git -c checkout.workers=0 checkout --quiet --detach FETCH_HEAD
    git apply --index --allow-empty "$patch"
    [[ "$(git write-tree)" == "$tree" ]] || die "Reconstructed tree does not match the signed tree $tree"
  )
  log "Reconstructed the verified tree."
}

# Points the baked-in update feeds at <feed>mac/ in the disposable checkout.
patch_feed() { # checkout
  local checkout="$1"
  T3_FEED_TARGET="${FEED}mac/" T3_FEED_LITERAL="$GITHUB_FEED" T3_FEED_ROOT="$checkout" \
    T3_FEED_FILES="${FEED_PATCH_FILES[*]}" "$NODE" --input-type=module -e '
      import { readFileSync, writeFileSync } from "node:fs";
      import { join } from "node:path";
      const { T3_FEED_TARGET: target, T3_FEED_LITERAL: literal, T3_FEED_ROOT: root } = process.env;
      for (const file of process.env.T3_FEED_FILES.split(" ")) {
        const path = join(root, file);
        const parts = readFileSync(path, "utf8").split(literal);
        if (parts.length !== 2) {
          console.error(`${file}: expected exactly one feed URL literal, found ${parts.length - 1}`);
          process.exit(1);
        }
        writeFileSync(path, parts.join(target));
      }
    ' || die "Could not point the update feed at the Mac feed"
  log "Update feeds in the disposable source now use ${FEED}mac/."
}

# ---------------------------------------------------------------------------
# Build (macOS arm64 only)
# ---------------------------------------------------------------------------
PNPM_DIR="" CARGO_DIR=""
preflight() {
  [[ "$(uname -s)" == Darwin && "$(uname -m)" == arm64 ]] || die "This script builds on Apple Silicon macOS only."
  [[ -x "$NODE" ]] || die "Missing $NODE"
  local candidate
  for candidate in "$TOOLS/pnpm12/node_modules/.bin" "$TOOLS/pnpm12/bin" "$TOOLS/pnpm12"; do
    if [[ -x "$candidate/pnpm" ]]; then PNPM_DIR="$candidate"; break; fi
  done
  [[ -n "$PNPM_DIR" ]] || die "Missing pnpm under $TOOLS/pnpm12"
  local tool
  for tool in git curl codesign ditto lipo file tar; do
    command -v "$tool" >/dev/null 2>&1 || die "Missing required tool: $tool"
  done
  if command -v cargo >/dev/null 2>&1; then CARGO_DIR="$(dirname "$(command -v cargo)")"
  elif [[ -x "$HOME/.cargo/bin/cargo" ]]; then CARGO_DIR="$HOME/.cargo/bin"
  else die "Missing cargo (needed for the resource monitor)"; fi
}

on_low_battery() {
  command -v pmset >/dev/null 2>&1 || return 1
  local batt percent
  batt="$(pmset -g batt 2>/dev/null || true)"
  [[ "$batt" == *"Battery Power"* ]] || return 1
  percent="$(sed -nE 's/.*[^0-9]([0-9]{1,3})%.*/\1/p' <<<"$batt" | head -n 1)"
  [[ -n "$percent" ]] && (( percent < 50 ))
}

CLERK_PUBLISHABLE_KEY="" CLERK_JWT_TEMPLATE="" CLERK_CLI_OAUTH_CLIENT_ID="" RELAY_URL=""
read_connect_config() { # checkout
  local file="$1/.env.example" missing=""
  CLERK_PUBLISHABLE_KEY="$(sed -n 's|^T3CODE_CLERK_PUBLISHABLE_KEY=||p' "$file")"
  CLERK_JWT_TEMPLATE="$(sed -n 's|^T3CODE_CLERK_JWT_TEMPLATE=||p' "$file")"
  CLERK_CLI_OAUTH_CLIENT_ID="$(sed -n 's|^T3CODE_CLERK_CLI_OAUTH_CLIENT_ID=||p' "$file")"
  RELAY_URL="$(sed -n 's|^T3CODE_RELAY_URL=||p' "$file")"
  [[ -n "$CLERK_PUBLISHABLE_KEY" ]] || missing="$missing CLERK_PUBLISHABLE_KEY"
  [[ -n "$CLERK_JWT_TEMPLATE" ]] || missing="$missing CLERK_JWT_TEMPLATE"
  [[ -n "$CLERK_CLI_OAUTH_CLIENT_ID" ]] || missing="$missing CLERK_CLI_OAUTH_CLIENT_ID"
  [[ "$RELAY_URL" == https://* ]] || missing="$missing RELAY_URL"
  [[ -z "$missing" ]] || die ".env.example is missing T3 Connect values:$missing"
}

# Build steps run with a scrubbed environment: no tokens or signing secrets leak in, and
# the checkout's own binaries are found after install.
run_in_build_env() { # checkout cmd...
  local checkout="$1"; shift
  local path="$(dirname "$NODE"):$PNPM_DIR:$checkout/node_modules/.bin:$CARGO_DIR:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
  local env_args=(
    "HOME=$HOME" "USER=${USER:-$(id -un)}" "LOGNAME=${LOGNAME:-$(id -un)}" "PATH=$path"
    "TMPDIR=${TMPDIR:-/tmp}" "LANG=${LANG:-en_US.UTF-8}" "SHELL=/bin/bash" "CI=true"
    "T3CODE_CLERK_PUBLISHABLE_KEY=$CLERK_PUBLISHABLE_KEY"
    "T3CODE_CLERK_JWT_TEMPLATE=$CLERK_JWT_TEMPLATE"
    "T3CODE_CLERK_CLI_OAUTH_CLIENT_ID=$CLERK_CLI_OAUTH_CLIENT_ID"
    "T3CODE_RELAY_URL=$RELAY_URL"
    "T3CODE_TELEMETRY_CHANNEL=dev"
  )
  [[ ! -d "$TOOLS/pnpm-store" ]] || env_args+=("npm_config_store_dir=$TOOLS/pnpm-store")
  local var
  for var in DEVELOPER_DIR HTTPS_PROXY https_proxy HTTP_PROXY http_proxy NO_PROXY no_proxy SSL_CERT_FILE; do
    if [[ -n "${!var:-}" ]]; then env_args+=("$var=${!var}"); fi
  done
  (cd "$checkout" && env -i "${env_args[@]}" "$@")
}

build_all() { # checkout version -> artifacts under <checkout>/release and <checkout>/release-cli
  local checkout="$1" version="$2" want_node
  read_connect_config "$checkout"
  want_node="$(sed -n 's/.*"node": *"\([^"]*\)".*/\1/p' "$checkout/package.json" | head -n 1)"
  if [[ -n "$want_node" && "$("$NODE" -v)" != "v$want_node" ]]; then
    log "WARNING: node is $("$NODE" -v); the repo pins $want_node."
  fi

  log "Installing dependencies."
  run_in_build_env "$checkout" pnpm install --frozen-lockfile \
    '--filter=t3...' '--filter=@t3tools/web...' '--filter=@t3tools/desktop...' '--filter=@t3tools/scripts...'
  [[ -x "$checkout/node_modules/.bin/vp" ]] || die "vp was not installed by the workspace install"

  run_in_build_env "$checkout" node scripts/update-release-package-versions.ts "$version"
  log "Building the JS bundle."
  run_in_build_env "$checkout" vp run build:desktop:bundle
  run_in_build_env "$checkout" node scripts/apply-web-brand-assets.ts production apps/server/dist/client
  log "Building the CLI single-executable."
  run_in_build_env "$checkout" node apps/server/scripts/cli.ts build-exe --verbose

  log "Building the resource monitor."
  run_in_build_env "$checkout" cargo build --locked --release \
    --manifest-path native/resource-monitor/Cargo.toml --target aarch64-apple-darwin
  mkdir -p "$checkout/.cli-resource-monitor/darwin-arm64"
  cp "$checkout/native/resource-monitor/target/aarch64-apple-darwin/release/t3-resource-monitor" \
    "$checkout/.cli-resource-monitor/darwin-arm64/"

  log "Building the CLI archive (ad hoc signed)."
  run_in_build_env "$checkout" node scripts/build-cli-archive.ts \
    --platform mac --arch arm64 --version "$version" \
    --resource-monitor-dir "$checkout/.cli-resource-monitor" --output-dir release-cli
  run_in_build_env "$checkout" node scripts/smoke-cli-archive.ts \
    --archive "release-cli/t3-$version-darwin-arm64.tar.gz" --expect-version "$version"

  log "Building the desktop app (ad hoc signed)."
  run_in_build_env "$checkout" env \
    T3CODE_DESKTOP_REUSE_RESOURCE_MONITOR=true "T3CODE_DESKTOP_UPDATE_REPOSITORY=$REPO" \
    vp run dist:desktop:artifact --platform mac --target dmg --arch arm64 \
    --build-version "$version" --skip-build --verbose
}

# Checks the artifacts that will be staged (the zip's app and the CLI tarball), as the
# workflow's "Verify macOS signatures" step does for the DMG app and the CLI.
verify_signatures() { # checkout version
  local checkout="$1" version="$2" work app cli file
  work="$checkout/.verify-mac"
  mkdir -p "$work/app" "$work/cli"
  ditto -x -k "$checkout/release/T3-Code-$version-arm64.zip" "$work/app"
  tar -xzf "$checkout/release-cli/t3-$version-darwin-arm64.tar.gz" -C "$work/cli"
  app="$(ls -d "$work"/app/*.app 2>/dev/null | head -n 1)"
  [[ -n "$app" ]] || die "No .app inside T3-Code-$version-arm64.zip"

  adhoc_check() {
    local target="$1" details
    codesign --verify --deep --strict --verbose=2 "$target" || die "codesign verification failed: $target"
    details="$(codesign --display --verbose=4 "$target" 2>&1)"
    grep -q '^Signature=adhoc' <<<"$details" || die "$target is not ad hoc signed"
  }
  adhoc_check "$app"
  while IFS= read -r -d '' file; do
    if file -b "$file" | grep -q 'Mach-O'; then
      codesign --verify --strict "$file" || die "Invalid signature: $file"
      lipo -archs "$file" | grep -qw arm64 || die "No arm64 slice: $file"
    fi
  done < <(find "$app" -type f \( -perm -u+x -o -name '*.dylib' -o -name '*.node' \) -print0)
  cli="$(find "$work/cli" -maxdepth 3 -type f -name t3 -perm -u+x -print -quit)"
  [[ -n "$cli" ]] || die "t3 executable missing from the CLI archive"
  adhoc_check "$cli"
  [[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$app/Contents/Info.plist")" == "$version" ]] \
    || die "App version is not $version"
  log "macOS signatures verified (ad hoc)."
}

# Optional: launch the packaged app once (opens a window, so off for a background job).
launch_check() { # checkout
  local checkout="$1" app exe
  app="$(ls -d "$checkout"/.verify-mac/app/*.app | head -n 1)"
  exe="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleExecutable' "$app/Contents/Info.plist")"
  run_in_build_env "$checkout" node scripts/smoke-desktop-app.ts \
    --artifacts-dir "$checkout/.desktop-launch-check" --executable "$app/Contents/MacOS/$exe"
}

# Stages the three release files plus SHA256SUMS atomically.
stage() { # artifacts_dir version
  local src="$1" version="$2" tmp final name
  local names=("latest-mac.yml" "t3-$version-darwin-arm64.tar.gz" "T3-Code-$version-arm64.zip")
  final="$RELEASES/$version"
  mkdir -p "$RELEASES"
  tmp="$(mktemp -d "$RELEASES/.staging-$version.XXXXXX")"
  for name in "${names[@]}"; do
    [[ -s "$src/$name" ]] || { rm -rf "$tmp"; die "Expected release file $name was not produced."; }
    cp "$src/$name" "$tmp/$name"
  done
  grep -qx "version: $version" "$tmp/latest-mac.yml" || { rm -rf "$tmp"; die "latest-mac.yml does not declare version $version."; }
  grep -qF "T3-Code-$version-arm64.zip" "$tmp/latest-mac.yml" || { rm -rf "$tmp"; die "latest-mac.yml does not reference the zip."; }
  (cd "$tmp" && sum256 "${names[@]}" > SHA256SUMS && check256 SHA256SUMS >/dev/null) \
    || { rm -rf "$tmp"; die "SHA256SUMS self-check failed"; }
  chmod 755 "$tmp"
  chmod 644 "$tmp"/*
  [[ ! -e "$final" ]] || { rm -rf "$tmp"; die "$final already exists"; }
  mv "$tmp" "$final"
  log "Staged $final"
}

# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------
# Runs in a subshell with set -e active (it is never called from a condition).
build_version() { # version
  local version="$1" source_dir="$BUILD_DIR/source" checkout="$BUILD_DIR/checkout" artifacts="$BUILD_DIR/artifacts" out name
  local build_log="$STATE/build-$version.log" rc
  mkdir -p "$source_dir" "$artifacts"

  for name in SHA256SUMS SHA256SUMS.sig source.txt rebase.patch; do
    fetch "${FEED}v$version/$name" "$source_dir/$name" || die "Could not download v$version/$name from the feed"
  done
  out="$("$NODE" "$VERIFY" verify "$source_dir" "$version")" || die "Verification failed for $version"
  parse_verified "$out"
  [[ "$VERSION" == "$version" ]] || die "Signed version mismatch"
  if [[ "$version" == "$LATEST_VERSION" ]]; then
    [[ "$FORK" == "$LATEST_FORK" && "$TREE" == "$LATEST_TREE" ]] || die "Versioned source differs from the feed's latest source"
  fi
  log "Verified signed source for $version (fork $FORK, tree $TREE)."

  reconstruct_tree "$checkout" "$source_dir/rebase.patch" "$FORK" "$TREE"
  patch_feed "$checkout"

  if [[ -n "${T3_FALLBACK_BUILD_HOOK:-}" && "$TEST" == 1 ]]; then
    "$T3_FALLBACK_BUILD_HOOK" "$checkout" "$version" "$artifacts"
  else
    preflight
    log "Building $version (log: $build_log)."
    # Keep the Mac awake for the duration of the build.
    if command -v caffeinate >/dev/null 2>&1; then caffeinate -i -w $$ & fi
    set +e
    ( set -e; build_all "$checkout" "$version" ) >"$build_log" 2>&1
    rc=$?
    set -e
    if (( rc != 0 )); then tail -n 30 "$build_log" >&2; die "Build failed for $version (exit $rc)"; fi
    set +e
    ( set -e; verify_signatures "$checkout" "$version" ) >>"$build_log" 2>&1
    rc=$?
    set -e
    if (( rc != 0 )); then tail -n 15 "$build_log" >&2; die "Signature verification failed for $version"; fi
    if [[ "${T3_FALLBACK_LAUNCH_CHECK:-}" == 1 ]]; then
      launch_check "$checkout" >>"$build_log" 2>&1 || die "Launch check failed"
    fi
    cp "$checkout/release/latest-mac.yml" "$checkout/release/T3-Code-$version-arm64.zip" \
      "$checkout/release-cli/t3-$version-darwin-arm64.tar.gz" "$artifacts/"
    # Smoke-test the exact bytes about to be staged.
    run_in_build_env "$checkout" node scripts/smoke-cli-archive.ts \
      --archive "$artifacts/t3-$version-darwin-arm64.tar.gz" --expect-version "$version" >>"$build_log" 2>&1 \
      || die "CLI smoke test failed"
  fi
  stage "$artifacts" "$version"
}

LATEST_FORK="" LATEST_TREE="" LATEST_VERSION=""
MAX_PER_RUN="${T3_FALLBACK_MAX_PER_RUN:-3}"
version_number() { echo "${1##*.}"; }

# The versions to build, oldest first: those the signed index lists above the newest staged one that are not staged.
# Nothing staged yet, or no index, means the latest alone: history is never back-filled and nothing goes below what is staged.
build_queue() { # latest versions_csv highest
  local latest="$1" csv="$2" highest="$3" v
  if [[ -z "$csv" || -z "$highest" ]]; then echo "$latest"; return 0; fi
  local IFS=,
  for v in $csv; do
    if (( $(version_number "$v") > highest )) && [[ ! -d "$RELEASES/$v" ]]; then echo "$v"; fi
  done
}

run_once() { # force requested_version
  local force="$1" requested="${2:-}" version out name latest_dir highest v built=0 rc listed
  mkdir -p "$STATE" "$RELEASES" "$WORK"
  if [[ -f "$STATE/launchd.log" && $(wc -c <"$STATE/launchd.log") -gt 1048576 ]]; then : >"$STATE/launchd.log"; fi
  resolve_feed

  if [[ "$force" != 1 ]] && younger_than "$STATE/last-check" "$CHECK_INTERVAL"; then
    log "Checked recently; nothing to do."
    return 0
  fi
  if [[ "$force" != 1 ]] && on_low_battery; then
    log "On battery below 50%; skipping."
    return 0
  fi
  acquire_lock
  trap cleanup EXIT

  latest_dir="$STATE/feed-latest"
  rm -rf "$latest_dir"; mkdir -p "$latest_dir"
  for name in SHA256SUMS SHA256SUMS.sig source.txt; do
    if ! fetch "$FEED$name" "$latest_dir/$name"; then
      log "Could not reach the feed ($name); will retry."
      return 0
    fi
  done
  # The signed manifest says whether the feed has an index (older feeds have none). If it lists one it is required: failing to
  # get it must never turn into "build only the latest", which is how a release gets skipped. The verifier checks its hash.
  if grep -q '  versions\.txt$' "$latest_dir/SHA256SUMS"; then
    if ! fetch "${FEED}versions.txt" "$latest_dir/versions.txt"; then
      log "Could not reach the feed (versions.txt); will retry."
      return 0
    fi
  fi
  touch "$STATE/last-check"
  out="$("$NODE" "$VERIFY" latest "$latest_dir")" || die "The feed's signed latest source did not verify"
  parse_verified "$out"
  version="$VERSION"
  listed="$VERSIONS"
  LATEST_FORK="$FORK" LATEST_TREE="$TREE" LATEST_VERSION="$version"
  if [[ -n "$requested" && "$requested" != "$version" ]]; then
    case ",$listed," in *",$requested,"*) ;; *) die "Requested $requested but the feed's latest is $version" ;; esac
  fi

  highest="$(ls "$RELEASES" 2>/dev/null | sed -n 's/^0\.2\.\([1-9][0-9]*\)$/\1/p' | sort -n | tail -n 1)"
  if [[ -n "$highest" && "$(version_number "$version")" -lt "$highest" && "$force" != 1 ]]; then
    die "Feed offers $version but 0.2.$highest is already staged (possible replay)"
  fi
  local queue
  if [[ -n "$requested" ]]; then queue="$requested"; else queue="$(build_queue "$version" "$listed" "$highest")"; fi
  if [[ -z "$queue" || ( -d "$RELEASES/$version" && "$queue" == "$version" ) ]]; then
    log "$version is already staged."
    return 0
  fi
  [[ -n "$listed" ]] && log "Versions to build, oldest first: $(echo $queue)"

  for v in $queue; do
    if [[ -d "$RELEASES/$v" ]]; then continue; fi
    # A release that can never build here would hold every later one back; a person may list it (one 0.2.N per line) in $STATE/skip-versions.
    if grep -qx "$v" "$STATE/skip-versions" 2>/dev/null; then log "$v is listed in skip-versions; skipping it."; continue; fi
    if [[ "$force" != 1 ]] && younger_than "$STATE/failed-$v" "$RETRY_INTERVAL"; then
      log "$v failed recently; not retrying yet (later versions wait for it)."
      return 0
    fi
    if (( built >= MAX_PER_RUN )); then
      log "Built $built version(s) this run; the rest continue on the next check."
      return 0
    fi
    BUILD_DIR="$WORK/$v"
    rm -rf "$BUILD_DIR"
    set +e
    ( set -e; build_version "$v" )
    rc=$?
    set -e
    if (( rc != 0 )); then
      touch "$STATE/failed-$v"
      return 1  # order matters: nothing after a version that did not build
    fi
    rm -f "$STATE/failed-$v"
    built=$((built + 1))
  done
}

main() {
  local mode="run" force=0 requested=""
  while (( $# )); do
    case "$1" in
      run|check) mode="$1" ;;
      --force) force=1 ;;
      --version) shift; requested="${1:-}" ;;
      -h|--help) sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed '$d'; return 0 ;;
      *) die "Unknown argument: $1" ;;
    esac
    shift
  done
  if [[ "$mode" == check ]]; then
    local dir out
    mkdir -p "$STATE"
    resolve_feed
    dir="$(mktemp -d "$STATE/check.XXXXXX")"
    for name in SHA256SUMS SHA256SUMS.sig source.txt; do fetch "$FEED$name" "$dir/$name" || { rm -rf "$dir"; die "Could not fetch $name"; }; done
    out="$("$NODE" "$VERIFY" latest "$dir")" || { rm -rf "$dir"; die "The feed's signed latest source did not verify"; }
    rm -rf "$dir"
    parse_verified "$out"
    if [[ -d "$RELEASES/$VERSION" ]]; then echo "$VERSION staged"; else echo "$VERSION not staged"; fi
    return 0
  fi
  run_once "$force" "$requested"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi
