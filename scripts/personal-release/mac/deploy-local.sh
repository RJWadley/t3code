#!/bin/bash
# Deploys a Mac-built release from ~/t3-fork/local-releases/<version> to this Mac's live T3 service
# and personal client, without waiting for the slow transfer to WSL. Run it on the Mac, detached
# (nohup) so a dropped SSH session cannot interrupt a switch.
#
#   deploy-local.sh <version> prepare   verify, back up, install the runtime. Changes nothing live.
#   deploy-local.sh <version> switch    prepare, then switch the service with health check and rollback.
#   deploy-local.sh <version> client    replace ~/Applications/T3 Personal.app (skips while it runs).
#
# Results: ~/t3-fork/local-fallback/deploy/result (OK | NOT_SWITCHED | ROLLED_BACK | FAILED).
set -euo pipefail
V="${1:?usage: deploy-local.sh <version> prepare|switch|client}"; MODE="${2:?mode}"
[[ "$V" =~ ^0\.2\.[1-9][0-9]*$ ]] || { echo "bad version" >&2; exit 1; }
T3=$HOME/.t3; VER=$T3/runtime/versions
REL=$HOME/t3-fork/local-releases/$V
D=$HOME/t3-fork/local-fallback/deploy; mkdir -p "$D"
APP=$HOME/Applications/"T3 Personal.app"
ENV_URL=http://127.0.0.1:3773/.well-known/t3/environment
log() { echo "$(date +%T) $*"; }
envjson() { curl -s -m 5 "$ENV_URL"; }
field() { /usr/bin/python3 -c 'import sys,json; print(json.load(sys.stdin).get(sys.argv[1],""))' "$1" 2>/dev/null; }
serving() { envjson | field serverVersion; }
idle() { [[ -z "$(pgrep -P "$(pgrep -f 'versions/.*/t3 serve' | head -1)" -f 'codex|claude|opencode|gemini' || true)" ]]; }

prepare() {
  log "staged hashes"; (cd "$REL" && shasum -a 256 -c SHA256SUMS)
  rm -rf "$D/x" "$D/app"; mkdir -p "$D/x" "$D/app"
  tar -xzf "$REL/t3-$V-darwin-arm64.tar.gz" -C "$D/x"
  local srv="$D/x/t3-$V-darwin-arm64"
  [[ "$("$srv/t3" --version)" == "t3 v$V" ]]
  codesign --verify --strict "$srv/t3"; codesign -dv "$srv/t3" 2>&1 | grep -q Signature=adhoc
  ditto -x -k "$REL/T3-Code-$V-arm64.zip" "$D/app"
  local app; app=$(ls -d "$D"/app/*.app | head -1)
  codesign --verify --deep --strict "$app"; codesign -dv "$app" 2>&1 | grep -q Signature=adhoc
  [[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$app/Contents/Info.plist")" == "$V" ]]
  log "server and client $V verified (ad hoc)"
  local bk="$HOME/t3-fork/backups/pre-$V-$(date +%Y%m%d-%H%M%S)"; mkdir -p "$bk/runtime"
  cp -cR "$T3/userdata" "$bk/userdata"
  for db in statev2 state server-owner; do
    local f="$T3/userdata/$db.sqlite"; [[ -s "$f" ]] || continue
    rm -f "$bk/userdata/$db.sqlite"{,-wal,-shm,-journal}
    sqlite3 "$f" ".backup '$bk/userdata/$db.sqlite'"
    [[ "$(sqlite3 "$bk/userdata/$db.sqlite" 'pragma integrity_check')" == ok ]]
  done
  cp -c "$T3/runtime/service-state.json" "$bk/runtime/"; cp -c "$HOME/Library/LaunchAgents/com.t3tools.t3code.service.plist" "$bk/"
  cp -cR "$T3/runtime/launcher" "$bk/runtime/launcher"; [[ -d "$APP" ]] && cp -cR "$APP" "$bk/T3 Personal.app"
  echo "BACKUP=$bk" > "$D/last-backup"; log "backup $bk ($(du -sh "$bk" | cut -f1))"
  if [[ ! -f "$VER/$V/.install-complete" ]]; then
    rm -rf "$VER/.staging-$V"; mkdir -p "$VER/.staging-$V"; cp -cR "$srv"/. "$VER/.staging-$V/"
    printf '%s\n' "$V" > "$VER/.staging-$V/.install-complete"; chmod 700 "$VER/.staging-$V"; mv "$VER/.staging-$V" "$VER/$V"
  fi
  log "runtime $V installed beside the running one"
}

switch() {
  local old bk; old=$(serving); bk=$(sed -n 's/^BACKUP=//p' "$D/last-backup")
  rm -f "$D/result"; [[ -d "$bk/userdata" && -n "$old" ]] || { echo FAILED > "$D/result"; exit 1; }
  local id_before; id_before=$(envjson | field environmentId)
  idle || { echo FAILED > "$D/result"; log "not idle; nothing changed"; exit 1; }
  log "switching $old -> $V"; "$VER/$V/t3" service install; "$VER/$V/t3" service restart
  for _ in $(seq 1 40); do   # 20 minutes; the launcher trial may run migrations
    sleep 30; [[ "$(serving)" == "$V" ]] && break
  done
  if [[ "$(serving)" == "$V" ]]; then
    [[ "$(envjson | field environmentId)" == "$id_before" ]] || { echo FAILED > "$D/result"; exit 1; }
    sleep 60; log "switched: $(serving)"; echo OK > "$D/result"; return
  fi
  if [[ "$(serving)" == "$old" ]]; then echo NOT_SWITCHED > "$D/result"; return; fi
  log "unhealthy; rolling back to $old"
  "$VER/$old/t3" service install --allow-downgrade; "$VER/$old/t3" service restart
  for _ in $(seq 1 20); do sleep 15; [[ "$(serving)" == "$old" ]] && break; done
  if [[ "$(serving)" != "$old" ]]; then
    launchctl bootout "gui/$(id -u)/com.t3tools.t3code.service" 2>/dev/null || true; sleep 5
    rm -f "$T3"/userdata/{statev2,state}.sqlite{,-wal,-shm}
    cp -c "$bk/userdata/statev2.sqlite" "$bk/userdata/state.sqlite" "$T3/userdata/"
    cp -c "$bk/runtime/service-state.json" "$T3/runtime/service-state.json"
    cp -c "$bk/com.t3tools.t3code.service.plist" "$HOME/Library/LaunchAgents/"
    launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.t3tools.t3code.service.plist"
    for _ in $(seq 1 20); do sleep 15; [[ "$(serving)" == "$old" ]] && break; done
  fi
  [[ "$(serving)" == "$old" ]] && echo ROLLED_BACK > "$D/result" || echo FAILED > "$D/result"
}

client() {
  pgrep -f "T3 Personal.app/Contents|T3 Code \(Beta\)" >/dev/null && { log "client is running; not replacing"; exit 3; }
  local new="$D/app/T3 Code (Beta).app" bk; bk=$(sed -n 's/^BACKUP=//p' "$D/last-backup")
  [[ -d "$new" && -n "$bk" ]] || { log "run prepare first"; exit 1; }
  rm -rf "$HOME/Applications/.T3-new.app"; ditto "$new" "$HOME/Applications/.T3-new.app"
  codesign --verify --deep --strict "$HOME/Applications/.T3-new.app"
  [[ -d "$APP" ]] && mv "$APP" "$bk/replaced-T3 Personal.app"
  mv "$HOME/Applications/.T3-new.app" "$APP"; codesign --verify --deep --strict "$APP"
  log "client replaced: $(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$APP/Contents/Info.plist")"
}

case "$MODE" in
  prepare) prepare ;;
  switch) prepare; switch ;;
  client) client ;;
  *) echo "unknown mode" >&2; exit 1 ;;
esac
