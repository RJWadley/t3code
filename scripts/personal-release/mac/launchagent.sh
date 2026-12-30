#!/bin/bash
# Installs or removes the per-user LaunchAgent for t3-local-fallback.sh. Run it yourself:
# nothing else in this directory touches launchd.
#
#   T3_PERSONAL_FEED_URL=https://host:port/ ./launchagent.sh install
#   ./launchagent.sh uninstall
#
# install copies the scripts to ~/t3-fork/local-fallback/bin (so a later checkout change
# cannot alter the agent), saves the feed URL to ~/t3-fork/local-fallback/feed-url (the URL
# never goes into git or the plist), writes ~/Library/LaunchAgents/<label>.plist and loads it.
set -euo pipefail

LABEL="dev.rjwadley.t3code.local-fallback"
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${T3_FALLBACK_ROOT:-$HOME/t3-fork}"
STATE="$ROOT/local-fallback"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

case "${1:-}" in
  install)
    feed="${T3_PERSONAL_FEED_URL:-}"
    [[ "$feed" =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~/-]*)?/$ ]] \
      || { echo "Set T3_PERSONAL_FEED_URL to an https URL with a trailing slash." >&2; exit 1; }
    mkdir -p "$STATE/bin" "$ROOT/local-releases" "$(dirname "$PLIST")"
    install -m 755 "$SELF_DIR/t3-local-fallback.sh" "$STATE/bin/t3-local-fallback.sh"
    install -m 644 "$SELF_DIR/verify_release.mjs" "$STATE/bin/verify_release.mjs"
    (umask 077 && printf '%s\n' "$feed" > "$STATE/feed-url")
    sed "s|@STATE@|$STATE|g" "$SELF_DIR/$LABEL.plist.template" > "$PLIST"
    plutil -lint "$PLIST"
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    launchctl bootstrap "$DOMAIN" "$PLIST"
    echo "Installed $LABEL. Run now with: launchctl kickstart $DOMAIN/$LABEL"
    ;;
  uninstall)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "Removed $LABEL. Scripts, state and staged releases under $ROOT are left in place."
    ;;
  *)
    echo "usage: launchagent.sh install|uninstall" >&2
    exit 2
    ;;
esac
