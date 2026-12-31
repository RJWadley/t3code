#!/usr/bin/env bash
# Build in a disposable sparse clone. Never merge into the working checkout.
set -euo pipefail
root="$HOME/.local/share/t3-personal"
export PATH="$root/bin:$HOME/.local/share/vite-plus/bin:$HOME/.local/share/pnpm/bin:$HOME/.cargo/bin:$HOME/.local/bin:$PATH"
export CI=1
export SSH_AUTH_SOCK="$HOME/.ssh/wsl2-ssh-agent.sock"
source "$root/feed.env"
export T3_PERSONAL_FEED_URL
exec 9>"$root/build.lock"
flock -n 9 || exit 0
repo="$HOME/Projects/t3code-personal"
scripts="$repo/scripts/personal-release"
# shellcheck source=pc/toolchain.sh
source "$scripts/pc/toolchain.sh"
last=100
if [[ -f "$root/feed/source.txt" ]]; then
  last=$(sed -n 's/^Version 0\.2\.//p' "$root/feed/source.txt")
  [[ "$last" =~ ^[0-9]+$ ]]
fi
version="0.2.$((last+1))"
if [[ -d "$root/stage/$version" ]]; then
  exec python3 -B "$scripts/local_feed.py" "$version"
fi
# fork_sync.py --stack publishes a verified candidate and builds from it instead of main.
fork_ref="${T3_PERSONAL_FORK_REF:-refs/heads/main}"
[[ "$fork_ref" =~ ^refs/heads/[A-Za-z0-9._/-]+$ ]]
ref=$(git -C "$repo" ls-remote origin "$fork_ref" | cut -f1)
upstream=$(git -C "$repo" remote get-url upstream)
if [[ -n "${T3_PERSONAL_UPSTREAM_TAG:-}" ]]; then
  # fork_sync.py picked an exact tag (any channel it follows): build that one, not the newest nightly.
  [[ "$T3_PERSONAL_UPSTREAM_TAG" =~ ^(v[0-9]+\.[0-9]+\.[0-9]+(-nightly\.[0-9]{8}\.[0-9]+)?|android-beta-[0-9]+)$ ]]
  tag="refs/tags/$T3_PERSONAL_UPSTREAM_TAG"
  git ls-remote --exit-code --refs --tags "$upstream" "$tag" >/dev/null
else
  tag=$(git ls-remote --refs --tags "$upstream" 'v*-nightly.*' | awk '$2 ~ /^refs\/tags\/v[0-9]+\.[0-9]+\.[0-9]+-nightly\.[0-9]{8}\.[0-9]+$/ {print $2}' | sort -V | tail -1)
fi
[[ -n "$tag" && "$ref" =~ ^[0-9a-f]{40}$ ]]
work=$(mktemp -d "$root/build.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
git clone --quiet --local --no-checkout "$repo" "$work/src"
cd "$work/src"
git remote set-url origin "$(git -C "$repo" remote get-url origin)"
git fetch --no-tags origin "$fork_ref"
git sparse-checkout set --no-cone '/*' '!/.repos/'
git checkout --detach "$ref"
git fetch --no-tags "$upstream" "$tag"
target=$(git rev-parse 'FETCH_HEAD^{commit}')
if grep -qx "Fork $ref" "$root/feed/source.txt" && grep -qx "Upstream $target" "$root/feed/source.txt"; then
  echo "Already current"; exit 0
fi
# The fork takes upstream with ordinary merges, so keep to that here: a rebase would replay every
# fork commit again and drop the conflict resolutions the fork's merge commits already hold. A
# tag the fork already contains needs nothing; a newer one is merged in this clone only.
if ! git merge-base --is-ancestor "$target" HEAD; then
  git -c user.name=local-build -c user.email=local@localhost merge --no-edit "$target"
fi
out="$work/output"
mkdir -p "$out/pc" "$out/android"
printf 'Fork %s\nUpstream %s\nTree %s\nVersion %s\n' "$ref" "$target" "$(git rev-parse 'HEAD^{tree}')" "$version" > "$out/source.txt"
git diff --binary --no-renames "$ref" HEAD > "$out/rebase.patch"
cp .env.example .env
# The timer's environment is minimal: use the repo's pinned Node and Vite+ (which fetches the
# pinned pnpm), not whatever pnpm is first on PATH, and fail now rather than after the Android
# build if Windows executables cannot run.
t3pc_setup_toolchain "$PWD"
t3pc_require_wsl_interop
vp install --frozen-lockfile
vp run check:changed "$target"
bash "$scripts/build-android.sh" "$version" "$out/android"
# The Android build writes only untracked output; the PC build rewrites tracked feed addresses itself.
git diff --quiet || { echo "nightly: the Android build changed tracked files" >&2; exit 1; }
bash "$scripts/build-pc.sh" "$version" "$out/pc"
mkdir -p "$root/stage"
test ! -e "$root/stage/$version"
mv "$out" "$root/stage/$version"
python3 -B "$scripts/local_feed.py" "$version"
