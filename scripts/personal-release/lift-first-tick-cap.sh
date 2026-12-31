#!/usr/bin/env bash
# Lifts the supervised first-build cap of the cadence once its first release is really built.
#
# The cadence was started with a drop-in that limits a tick to one nightly while the first build is watched. This runs after
# every tick (the unit's ExecStopPost) and does nothing until the state records a release as built, which requires the build to
# have pinned exactly the candidate. Then it removes the drop-in, reloads systemd so the next tick uses the unit as committed,
# and reports it once. If the reload fails the drop-in is put back and the next tick tries again.
set -uo pipefail
home="$HOME/.local/share/t3-personal"
dropin="${T3_CADENCE_DROPIN:-$HOME/.config/systemd/user/t3-personal-cadence.service.d/first-tick.conf}"
state="${T3_CADENCE_STATE_FILE:-$home/fork-sync/nightly.json}"
reports="${T3_CADENCE_REPORT_DIR:-$home/fork-sync/reports}"
[[ -e "$dropin" ]] || exit 0

version="$(python3 -I - "$state" <<'PY'
import json, sys
try:
    handled = json.load(open(sys.argv[1]))["handled"]
    built = [entry["version"] for entry in handled.values() if entry.get("built") is True and entry.get("version")]
except (OSError, ValueError, KeyError, AttributeError):
    built = []
print(min(built, key=lambda v: int(v.rsplit(".", 1)[1])) if built else "")
PY
)"
[[ -n "$version" ]] || exit 0

backup="$(mktemp)"
cp -- "$dropin" "$backup"
rm -f -- "$dropin"
if ! ${T3_CADENCE_RELOAD_CMD:-systemctl --user daemon-reload}; then
  cp -- "$backup" "$dropin"
  rm -f -- "$backup"
  echo "lift-first-tick-cap: systemd could not reload; the cap stays and the next tick tries again" >&2
  exit 1
fi
rm -f -- "$backup"
rmdir -- "$(dirname "$dropin")" 2>/dev/null || true

mkdir -p "$reports"
report="$reports/cadence-first-tick-cap-lifted.md"
printf '# Cadence first-tick cap lifted\n\nThe first release, `%s`, was built and pinned exactly its candidate, so the supervised limit of one nightly per tick is gone.\nTicks now use the unit as committed (`--max-per-run 3`). Nothing else changed.\n' "$version" > "$report"
echo "lift-first-tick-cap: first release $version is built; cap lifted"
[[ -z "${T3_FORK_SYNC_REPORT_CMD:-}" ]] || "$T3_FORK_SYNC_REPORT_CMD" "$report" || true
exit 0
