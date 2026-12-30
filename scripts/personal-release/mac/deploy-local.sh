#!/bin/bash
# Deploys a Mac-built release from ~/t3-fork/local-releases/<version> to this Mac's live T3 service
# and personal client, without waiting for the slow transfer to WSL. Run it on the Mac, detached
# (nohup) so a dropped SSH session cannot interrupt a switch.
#
#   deploy-local.sh <version> prepare   verify, back up, install the runtime. Changes nothing live.
#   deploy-local.sh <version> switch    prepare, then switch the service with health check and rollback.
#   deploy-local.sh <version> client    replace ~/Applications/T3 Personal.app (skips while it runs).
#
# Results: ~/t3-fork/local-fallback/deploy/{result,client-result}
#          (OK | NOT_SWITCHED | ROLLED_BACK | FAILED, and CLIENT_OK | CLIENT_RESTORED).
#
# No app bundle is ever left where Spotlight or Launch Services can see it. Every bundle this script
# unpacks lives in ~/t3-fork/local-fallback/stage.noindex (a *.noindex folder is skipped by Spotlight)
# and is removed when the script exits. The client's rollback is a verified zip in the backup folder.
# Data backups are never pruned, and a database is never restored automatically.
set -euo pipefail
V="${1:?usage: deploy-local.sh <version> prepare|switch|client}"; MODE="${2:?mode}"
[[ "$V" =~ ^0\.2\.[1-9][0-9]*$ ]] || { echo "bad version" >&2; exit 1; }
T3=$HOME/.t3; VER=$T3/runtime/versions
REL=$HOME/t3-fork/local-releases/$V
D=$HOME/t3-fork/local-fallback/deploy; mkdir -p "$D"
STAGE=$HOME/t3-fork/local-fallback/stage.noindex
APP=$HOME/Applications/"T3 Personal.app"
ENV_URL=http://127.0.0.1:3773/.well-known/t3/environment
LSREG=/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister
WORK=""; HOLD=""; SWAP=none; OLD_INODE=""; NEW_INODE=""
log() { echo "$(date +%T) $*"; }
envjson() { curl -s -m 5 "$ENV_URL"; }
field() { /usr/bin/python3 -c 'import sys,json; print(json.load(sys.stdin).get(sys.argv[1],""))' "$1" 2>/dev/null; }
serving() { envjson | field serverVersion; }
idle() { [[ -z "$(pgrep -P "$(pgrep -f 'versions/.*/t3 serve' | head -1)" -f 'codex|claude|opencode|gemini' || true)" ]]; }
inode() { stat -c %i "$1" 2>/dev/null || stat -f %i "$1"; }
app_version() { /usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$1/Contents/Info.plist"; }
app_valid() { codesign --verify --deep --strict "$1"; }
first_app() { local a; a=$(ls -d "$1"/*.app 2>/dev/null | head -n 1) && [[ -n "$a" ]] && echo "$a"; }
unregister() { [[ -x "$LSREG" ]] && "$LSREG" -u "$1" >/dev/null 2>&1 || true; }

init_work() {
  (umask 077; mkdir -p "$STAGE"); chmod 700 "$STAGE"
  WORK=$(mktemp -d "$STAGE/work.XXXXXX")
}
# Removes only the folder this run created, after unregistering any bundle in it.
clean_work() {
  [[ -n "$WORK" && "$WORK" == "$STAGE"/work.* && -d "$WORK" ]] || return 0
  local a; for a in "$WORK"/*/*.app "$WORK"/*/*/*.app; do [[ -d "$a" ]] && unregister "$a"; done
  rm -rf "$WORK"; WORK=""
}

# Puts the original client back if the swap did not finish: the new bundle is moved out of the live
# path only if it is the one this run placed, and the original returns only if its identity matches.
restore_client() {
  if [[ "$SWAP" == placed && -d "$APP" && "$(inode "$APP")" == "$NEW_INODE" ]]; then
    mv "$APP" "$WORK/rejected.new" 2>/dev/null || rm -rf "$APP"
  fi
  if [[ -z "$OLD_INODE" ]]; then SWAP=restored   # first install: nothing was replaced
  elif [[ -d "$HOLD" && ! -e "$APP" ]] && mv "$HOLD" "$APP" && [[ "$(inode "$APP")" == "$OLD_INODE" ]]; then SWAP=restored
  fi
  if [[ "$SWAP" == restored ]]; then
    log "swap did not finish; the original client is back in place"
    echo CLIENT_RESTORED > "$D/client-result"
  else
    log "COULD NOT RESTORE the client automatically. The original is at: $HOLD (rollback zip is in the backup folder)"
    echo CLIENT_FAILED > "$D/client-result"
  fi
}
finish() {
  local rc=$?; trap - EXIT
  if [[ "$SWAP" == held || "$SWAP" == placed ]]; then restore_client || true; fi
  clean_work
  exit "$rc"
}
trap finish EXIT
trap 'exit 130' INT; trap 'exit 143' TERM

# A zip of the installed client in the backup folder, checked by unpacking it, never a visible .app.
archive_client() { # backup-dir
  [[ -d "$APP" ]] || { log "no installed client to archive"; return 0; }
  local ver zip; ver=$(app_version "$APP"); zip="$1/client-T3-Personal-$ver.zip"
  if [[ ! -f "$zip" ]]; then
    ditto -c -k --keepParent "$APP" "$zip.partial"; mv "$zip.partial" "$zip"; chmod 600 "$zip"
  fi
  unzip -tq "$zip" >/dev/null
  local t a; t=$(mktemp -d "$WORK/verify.XXXXXX"); ditto -x -k "$zip" "$t"
  a=$(first_app "$t"); app_valid "$a"; [[ "$(app_version "$a")" == "$ver" ]]
  unregister "$a"; rm -rf "$t"
  log "client $ver archived and verified: $zip"
}

prepare() {
  log "staged hashes"; (cd "$REL" && shasum -a 256 -c SHA256SUMS)
  init_work
  mkdir -p "$WORK/x" "$WORK/app"
  tar -xzf "$REL/t3-$V-darwin-arm64.tar.gz" -C "$WORK/x"
  local srv="$WORK/x/t3-$V-darwin-arm64"
  [[ "$("$srv/t3" --version)" == "t3 v$V" ]]
  codesign --verify --strict "$srv/t3"; codesign -dv "$srv/t3" 2>&1 | grep -q Signature=adhoc
  ditto -x -k "$REL/T3-Code-$V-arm64.zip" "$WORK/app"
  local app; app=$(first_app "$WORK/app")
  app_valid "$app"; codesign -dv "$app" 2>&1 | grep -q Signature=adhoc
  [[ "$(app_version "$app")" == "$V" ]]
  log "server and client $V verified (ad hoc)"
  local bk="$HOME/t3-fork/backups/pre-$V-$(date +%Y%m%d-%H%M%S)" cur
  cur=$(sed -n 's/.*"activeVersion": *"\([^"]*\)".*/\1/p' "$T3/runtime/service-state.json")
  (umask 077; mkdir -p "$bk/runtime/versions"); chmod 700 "$bk" "$bk/runtime"
  cp -cR "$T3/userdata" "$bk/userdata"
  [[ -x "$VER/$cur/t3" ]] && cp -cR "$VER/$cur" "$bk/runtime/versions/$cur"   # the previous runtime, for a rollback
  for db in statev2 state server-owner; do
    local f="$T3/userdata/$db.sqlite"; [[ -s "$f" ]] || continue
    rm -f "$bk/userdata/$db.sqlite"{,-wal,-shm,-journal}
    sqlite3 "$f" ".backup '$bk/userdata/$db.sqlite'"
    [[ "$(sqlite3 "$bk/userdata/$db.sqlite" 'pragma integrity_check')" == ok ]]
  done
  cp -c "$T3/runtime/service-state.json" "$bk/runtime/"; cp -c "$HOME/Library/LaunchAgents/com.t3tools.t3code.service.plist" "$bk/"
  cp -cR "$T3/runtime/launcher" "$bk/runtime/launcher"
  archive_client "$bk"
  chmod -R go-rwx "$bk"
  [[ -x "$bk/runtime/versions/$cur/t3" ]] || { log "previous runtime $cur is missing from the backup"; exit 1; }
  echo "BACKUP=$bk" > "$D/last-backup"; log "backup $bk ($(du -sh "$bk" | cut -f1))"
  if [[ ! -f "$VER/$V/.install-complete" ]]; then
    rm -rf "$VER/.staging-$V"; mkdir -p "$VER/.staging-$V"; cp -cR "$srv"/. "$VER/.staging-$V/"
    printf '%s\n' "$V" > "$VER/.staging-$V/.install-complete"; chmod 700 "$VER/.staging-$V"; mv "$VER/.staging-$V" "$VER/$V"
  fi
  log "runtime $V installed beside the running one"
  clean_work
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
  # The database is never overwritten automatically: a migrated database is for a person to restore.
  if [[ "$(serving)" == "$old" ]]; then echo ROLLED_BACK > "$D/result"
  else log "still down after the rollback; verified backup at $bk (restore by hand)"; echo FAILED > "$D/result"; fi
}

client() {
  pgrep -f "$APP/Contents" >/dev/null && { log "client is running; not replacing"; exit 3; }
  local bk; bk=$(sed -n 's/^BACKUP=//p' "$D/last-backup" 2>/dev/null || true)
  [[ -d "$REL" && -n "$bk" && -d "$bk" ]] || { log "run prepare first"; exit 1; }
  rm -f "$D/client-result"
  (cd "$REL" && shasum -a 256 -c SHA256SUMS)
  init_work
  mkdir -p "$WORK/new"; ditto -x -k "$REL/T3-Code-$V-arm64.zip" "$WORK/new"
  local new; new=$(first_app "$WORK/new")
  app_valid "$new"; codesign -dv "$new" 2>&1 | grep -q Signature=adhoc; [[ "$(app_version "$new")" == "$V" ]]
  archive_client "$bk"   # the rollback zip is verified before anything live changes
  NEW_INODE=$(inode "$new"); HOLD="$STAGE/hold-$V-$$"   # no .app suffix: not a bundle to Spotlight or Launch Services
  mkdir -p "$(dirname "$APP")"
  if [[ -d "$APP" ]]; then OLD_INODE=$(inode "$APP"); mv "$APP" "$HOLD"; SWAP=held; fi
  mv "$new" "$APP"; SWAP=placed
  app_valid "$APP"; codesign -dv "$APP" 2>&1 | grep -q Signature=adhoc; [[ "$(app_version "$APP")" == "$V" ]]
  SWAP=done
  if [[ -n "$OLD_INODE" && "$HOLD" == "$STAGE"/hold-* && -d "$HOLD" ]]; then unregister "$HOLD"; rm -rf "$HOLD"; fi
  echo CLIENT_OK > "$D/client-result"
  log "client replaced: $(app_version "$APP")"
}

case "$MODE" in
  prepare) prepare ;;
  switch) prepare; switch ;;
  client) client ;;
  *) echo "unknown mode" >&2; exit 1 ;;
esac
