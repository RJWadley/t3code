#!/usr/bin/env bash
# Build the unsigned personal arm64 Android APK from an ISOLATED, DISPOSABLE source tree.
#
#   cd <isolated-tree> && T3_PERSONAL_FEED_URL=https://host/ build-android.sh 0.2.N /abs/outdir
#
# The working directory must be a throwaway copy of the repo (for example a `git archive`
# export) with dependencies installed (`pnpm install --frozen-lockfile --filter "@t3tools/mobile..."`)
# and a `.env` copied from `.env.example`. This script edits tracked files in that tree, so never
# run it in a working checkout.
#
# Arguments
#   $1  stable version 0.2.N (stamped as versionName; versionCode is 1000 + N)
#   $2  absolute output directory; the APK is written to $2/t3-personal.apk
# Environment
#   T3_PERSONAL_FEED_URL  https URL ending in "/"; replaces the GitHub release download prefix
#                         in apps/mobile/src/features/updates/personal-apk.ts, so the app fetches
#                         t3-personal.apk from there.
#   JAVA_HOME, ANDROID_HOME  optional; default to ~/.cache/t3-personal-android/tools/{jdk,sdk}
#
# The APK carries the Expo template's temporary debug signature (T3_PERSONAL_UNSIGNED=1); re-sign
# it offline with `apksigner sign`. This script never reads signing material.
set -euo pipefail

die() { echo "build-android.sh: $*" >&2; exit 1; }

version="${1:-}"
outdir="${2:-}"
feed="${T3_PERSONAL_FEED_URL:-}"

[[ "$version" =~ ^0\.2\.([0-9]+)$ ]] || die "version must look like 0.2.N, got '$version'"
n="${BASH_REMATCH[1]}"
[[ "$outdir" == /* ]] || die "output directory must be an absolute path"
[[ -n "$feed" ]] || die "set T3_PERSONAL_FEED_URL (https URL with a trailing slash)"
[[ "$feed" =~ ^https://[A-Za-z0-9._~:/%@+-]+/$ ]] \
  || die "T3_PERSONAL_FEED_URL must be an https URL with a trailing slash and no query or quotes"

version_code=$((1000 + 10#$n))
(( version_code <= 2100000000 )) || die "versionCode $version_code is out of range"

tree="$PWD"
mobile="$tree/apps/mobile"
source_file="$mobile/src/features/updates/personal-apk.ts"
[[ -f "$source_file" && -f "$tree/pnpm-workspace.yaml" ]] || die "run this from the root of the isolated repo tree"
[[ -f "$tree/.env" ]] || die "missing .env (cp .env.example .env in the isolated tree)"
[[ -x "$mobile/node_modules/.bin/expo" ]] || die "mobile dependencies are not installed in this tree"

cache="$HOME/.cache/t3-personal-android"
export JAVA_HOME="${JAVA_HOME:-$cache/tools/jdk}"
export ANDROID_HOME="${ANDROID_HOME:-$cache/tools/sdk}"
export ANDROID_SDK_ROOT="$ANDROID_HOME"
export PATH="$JAVA_HOME/bin:$PATH"
[[ -x "$JAVA_HOME/bin/java" ]] || die "no JDK at $JAVA_HOME"
aapt="$(ls -d "$ANDROID_HOME"/build-tools/*/aapt 2>/dev/null | sort -V | tail -1 || true)"
[[ -n "$aapt" ]] || die "no Android build-tools under $ANDROID_HOME"

# Point the in-app updater at the private feed. Exactly one occurrence, or this tree was already edited.
OLD_PREFIX='https://github.com/RJWadley/t3code/releases/latest/download/' \
NEW_PREFIX="$feed" SOURCE_FILE="$source_file" python3 -I - <<'PY'
import os, pathlib
p = pathlib.Path(os.environ["SOURCE_FILE"])
old, new = os.environ["OLD_PREFIX"], os.environ["NEW_PREFIX"]
s = p.read_text()
if s.count(old) != 1:
    raise SystemExit(f"expected exactly one {old!r} in {p}, found {s.count(old)}")
p.write_text(s.replace(old, new))
PY
feed_url="${feed}t3-personal.apk"
grep -F "\"$feed_url\"" "$source_file" >/dev/null || die "feed URL substitution did not land"

export APP_VARIANT=production MOBILE_VERSION_POLICY=appVersion
export EXPO_NO_GIT_STATUS=1 EXPO_NO_TELEMETRY=1 EXPO_OFFLINE=1 CI=1
export NODE_OPTIONS="${NODE_OPTIONS:---max-old-space-size=4096}"
export T3_PERSONAL_ANDROID_VERSION_CODE="$version_code"
export T3_PERSONAL_UNSIGNED=1
export T3CODE_MOBILE_VERSION="$version"
unset T3_PERSONAL_SIGNING

cd "$mobile"
rm -rf android
./node_modules/.bin/expo prebuild --clean --platform android --no-install
cd android
grep -F "versionCode $version_code" app/build.gradle >/dev/null
grep -F "versionName \"$version\"" app/build.gradle >/dev/null
grep -F REQUEST_INSTALL_PACKAGES app/src/main/AndroidManifest.xml >/dev/null
if grep -F 'signingConfigs.personal' app/build.gradle >/dev/null; then
  die "the personal signing config was applied; this build must not need a key"
fi
./gradlew --no-daemon --max-workers=4 -PreactNativeArchitectures=arm64-v8a \
  :app:assembleRelease -x lintVitalAnalyzeRelease -x lintVitalRelease

apk="$PWD/app/build/outputs/apk/release/app-release.apk"
[[ -s "$apk" ]] || die "gradle produced no release APK"

badging="$("$aapt" dump badging "$apk")"
head -n1 <<<"$badging"
grep -F "package: name='dev.rjwadley.t3code' versionCode='$version_code' versionName='$version'" <<<"$badging" >/dev/null \
  || die "APK package/version mismatch"
grep -F "uses-permission: name='android.permission.REQUEST_INSTALL_PACKAGES'" <<<"$badging" >/dev/null \
  || die "APK lacks REQUEST_INSTALL_PACKAGES"
grep -Fx "native-code: 'arm64-v8a'" <<<"$badging" >/dev/null || die "APK is not arm64-only"

# The feed URL ships as a plain string in the Hermes bundle. Count matches with `grep -c` rather than
# `grep -q`, which would SIGPIPE unzip and trip pipefail. Other bundled code (the server/CLI release
# feed default in packages/shared) legitimately still names the GitHub feed, so only the APK URL is checked.
bundle_hits="$(unzip -p "$apk" assets/index.android.bundle | grep -acF "$feed_url" || true)"
(( bundle_hits > 0 )) || die "feed URL $feed_url not found in the APK's JS bundle"
echo "Embedded in assets/index.android.bundle: $feed_url"

mkdir -p "$outdir"
cp "$apk" "$outdir/t3-personal.apk"
echo "Built $outdir/t3-personal.apk ($version, versionCode $version_code)"
echo "SHA-256: $(sha256sum "$outdir/t3-personal.apk" | cut -d' ' -f1)"
echo "Debug-signed only: re-sign with apksigner before installing or publishing."
