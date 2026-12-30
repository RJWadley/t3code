#!/usr/bin/env bash
# Sourced by build-pc.sh and prepare-workdir.sh. Puts the project's pinned Node.js (the
# vp-managed runtime that package.json "engines.node" names) and Vite+ first on PATH, and
# provides patchelf from a one-off uv venv. Nothing is installed globally.
#
#   T3_PC_TOOLS   one-off tool cache (default ~/.cache/t3-personal-build/tools)
#   VP_HOME       Vite+ home (default ~/.local/share/vite-plus)

t3pc_log() { printf '\n==> %s\n' "$*" >&2; }
t3pc_die() { printf 'build-pc: %s\n' "$*" >&2; exit 1; }

# Windows executables run from WSL through interop. A systemd user service (the nightly timer)
# normally still works, but a stale or missing WSL_INTEROP can break it, so fall back to the
# newest live socket before giving up.
t3pc_require_wsl_interop() {
  local cmd="${T3_PC_CMD_EXE:-/mnt/c/Windows/System32/cmd.exe}" sock
  command -v wslpath >/dev/null || t3pc_die "wslpath missing: this build needs WSL"
  [[ -x "$cmd" ]] || t3pc_die "$cmd not found: Windows drives are not mounted"
  "$cmd" /c ver >/dev/null 2>&1 && return 0
  for sock in $(ls -t /run/WSL/*_interop 2>/dev/null); do
    if WSL_INTEROP="$sock" "$cmd" /c ver >/dev/null 2>&1; then
      export WSL_INTEROP="$sock"
      return 0
    fi
  done
  t3pc_die "cannot run Windows executables (WSL interop is unavailable)"
}

t3pc_setup_toolchain() {
  local root="${1:?repo root}"
  local want vp_home node_bin tools venv
  want="$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["engines"]["node"])' "$root/package.json")"
  vp_home="${VP_HOME:-$HOME/.local/share/vite-plus}"
  node_bin="$vp_home/js_runtime/node/$want/bin"
  [[ -x "$node_bin/node" ]] || t3pc_die "Node $want is not in $vp_home/js_runtime. Run: vp env install $want"
  export PATH="$node_bin:$root/node_modules/.bin:$vp_home/bin:$PATH"
  [[ "$(node -p process.versions.node)" == "$want" ]] || t3pc_die "node on PATH is not $want"
  command -v vp >/dev/null || t3pc_die "vp not found (looked in $vp_home/bin)"

  tools="${T3_PC_TOOLS:-${XDG_CACHE_HOME:-$HOME/.cache}/t3-personal-build/tools}"
  venv="$tools/patchelf-venv"
  if ! command -v patchelf >/dev/null && [[ ! -x "$venv/bin/patchelf" ]]; then
    command -v uv >/dev/null || t3pc_die "patchelf is missing and uv is unavailable to fetch it into a one-off venv"
    t3pc_log "Creating one-off patchelf venv in $venv"
    mkdir -p "$tools"
    uv venv --quiet "$venv"
    uv pip install --quiet --python "$venv/bin/python" patchelf
  fi
  if [[ -x "$venv/bin/patchelf" ]]; then export PATH="$venv/bin:$PATH"; fi
  command -v patchelf >/dev/null || t3pc_die "patchelf unavailable"
}
