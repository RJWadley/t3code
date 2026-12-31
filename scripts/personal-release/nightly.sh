#!/usr/bin/env bash
# Build in a disposable sparse clone. Never merge into the working checkout.
set -euo pipefail
root="$HOME/.local/share/t3-personal"
export PATH="$root/bin:$HOME/.local/share/vite-plus/bin:$HOME/.local/share/pnpm/bin:$HOME/.cargo/bin:$HOME/.local/bin:$PATH"
export CI=1
export SSH_AUTH_SOCK="$HOME/.ssh/wsl2-ssh-agent.sock"
source "$root/feed.env"
export T3_PERSONAL_FEED_URL
# Once the per-nightly cadence owns the builds (the marker is the cutover), only it may build, and it always says
# which candidate to build: a bare run would make a second, competing release of the same upstream.
if [[ -e "$root/cadence-owns-builds" && -z "${T3_PERSONAL_CANDIDATE:-}" ]]; then
  echo "nightly: the per-nightly cadence owns builds (remove $root/cadence-owns-builds to run this by hand)" >&2
  exit 0
fi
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
candidate="${T3_PERSONAL_CANDIDATE:-}"
if [[ -n "$candidate" ]]; then
  # A candidate made by fork_sync.py (local, never pushed). Fork is its first parent: the public main it was built from,
  # not whatever main is now, so the patch can never undo commits that landed since.
  [[ "$candidate" =~ ^[0-9a-f]{40}$ && -n "${T3_PERSONAL_UPSTREAM_TAG:-}" ]]
  ref=$(git -C "$repo" rev-list --parents -n 1 "$candidate" | cut -d' ' -f2)
else
  ref=$(git -C "$repo" ls-remote origin "$fork_ref" | cut -f1)
fi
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
remote_tip=$(git rev-parse 'FETCH_HEAD^{commit}')
git sparse-checkout set --no-cone '/*' '!/.repos/'
git checkout --detach "${candidate:-$ref}"
git fetch --no-tags "$upstream" "$tag"
target=$(git rev-parse 'FETCH_HEAD^{commit}')
if [[ -n "$candidate" ]]; then
  # Fork must be a commit the Mac can fetch from the fork remote: an ancestor of the remote main just fetched.
  git merge-base --is-ancestor "$ref" "$remote_tip" || { echo "nightly: Fork $ref is not on the fork remote, so the Mac could not fetch it" >&2; exit 1; }
  git merge-base --is-ancestor "$target" HEAD
  want_tree=$(git rev-parse 'HEAD^{tree}')
  if grep -qsx "Fork $ref" "$root/feed/source.txt" && grep -qsx "Upstream $target" "$root/feed/source.txt" && grep -qsx "Tree $want_tree" "$root/feed/source.txt"; then
    echo "Already current"; exit 0
  fi
elif grep -qx "Fork $ref" "$root/feed/source.txt" && grep -qx "Upstream $target" "$root/feed/source.txt"; then
  echo "Already current"; exit 0
fi
# The fork takes upstream with ordinary merges, so keep to that here: a rebase would replay every
# fork commit again and drop the conflict resolutions the fork's merge commits already hold. A
# tag the fork already contains needs nothing; a newer one is merged in this clone only.
if [[ -z "$candidate" ]] && ! git merge-base --is-ancestor "$target" HEAD; then
  git -c user.name=local-build -c user.email=local@localhost merge --no-edit "$target"
fi
out="$work/output"
mkdir -p "$out/pc" "$out/android"
if [[ -n "$candidate" ]]; then
  # One pin for every target: source.txt + rebase.patch, replayed here the way the Mac will replay it.
  python3 -B "$scripts/release_source.py" pin --repo "$PWD" --candidate "$candidate" --upstream "$target" --version "$version" --out "$out" >/dev/null
else
  printf 'Fork %s\nUpstream %s\nTree %s\nVersion %s\n' "$ref" "$target" "$(git rev-parse 'HEAD^{tree}')" "$version" > "$out/source.txt"
  git diff --binary --no-renames "$ref" HEAD > "$out/rebase.patch"
fi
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
if [[ -n "${T3_PERSONAL_RELEASE_CONTEXT:-}" ]]; then
  # Notes for this exact source, compared with the previous SUCCESSFUL publication (the ledger), then into the manifest.
  python3 -B "$scripts/release_notes.py" generate --repo "$PWD" --context "$T3_PERSONAL_RELEASE_CONTEXT" --version "$version" \
    --stage "$out" --ledger "$root/releases.json" --config "$scripts/tracked-prs.json" >/dev/null
  python3 -B "$scripts/release_notes.py" inject --stage "$out" --latest "$out/pc/latest.yml"
fi
mkdir -p "$root/stage"
test ! -e "$root/stage/$version"
mv "$out" "$root/stage/$version"
python3 -B "$scripts/local_feed.py" "$version"
