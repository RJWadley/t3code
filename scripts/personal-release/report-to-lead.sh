#!/usr/bin/env bash
# Forwards fork-sync reports to the Improvement Lead thread without ever losing one.
#   report-to-lead.sh <report.md>   queue this report, then deliver everything queued, oldest first
#   report-to-lead.sh --flush       deliver what is queued (the unit runs this after every tick)
# A report is copied into the queue first and removed only after `t3 thread send` accepted it. A thread with an
# open question or approval would take the message as its ANSWER, so nothing is sent while one is pending: the
# reports wait in the queue and the next tick delivers them. The report files themselves stay in reports/.
set -uo pipefail
export PATH="$HOME/.local/bin:$HOME/.local/share/t3-personal/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
thread="${T3_FORK_SYNC_REPORT_THREAD:?T3_FORK_SYNC_REPORT_THREAD names the thread to report to}"
t3bin="${T3_FORK_SYNC_REPORT_T3:-t3}"
state="${T3_FORK_SYNC_REPORT_STATE:-$HOME/.local/share/t3-personal/fork-sync/reports}"
queue="$state/unsent"
pause="${T3_FORK_SYNC_REPORT_RETRY_SLEEP:-4}"
mkdir -p "$queue"
exec 9>"$state/.report.lock"
flock -w 120 9 || { echo "report-to-lead: another delivery holds the lock" >&2; exit 0; }

if [[ "${1:-}" != "--flush" ]]; then
  report="${1:?usage: report-to-lead.sh <report.md> | --flush}"
  [[ -f "$report" ]] || { echo "report-to-lead: no such report: $report" >&2; exit 2; }
  # Time first, so the queue keeps the order the reports were made in.
  cp -- "$report" "$queue/$(date -u +%Y%m%dT%H%M%S%N)-$(basename "$report")"
fi

pending_requests() { # prints the thread's open requests, or nothing at all when it cannot be read
  timeout 60 "$t3bin" thread show --json --messages 0 "$thread" 2>/dev/null \
    | python3 -I -c 'import json,sys; print(int(json.load(sys.stdin)["thread"]["pendingRequestCount"]))' 2>/dev/null
}

deliver() {
  local file="$1" attempt name
  name="$(basename -- "$file")"
  for attempt in 1 2 3; do
    if { printf 'Fork-sync report: %s\n\n' "${name#*-}"; cat -- "$file"; } | timeout 120 "$t3bin" thread send "$thread" - >/dev/null 2>&1; then
      return 0
    fi
    sleep "$pause"
  done
  return 1
}

shopt -s nullglob
files=("$queue"/*.md)
(( ${#files[@]} )) || exit 0
open="$(pending_requests)"
if [[ -z "$open" ]]; then
  echo "report-to-lead: could not read thread $thread; ${#files[@]} report(s) stay queued in $queue" >&2
  exit 1
fi
if [[ "$open" != 0 ]]; then
  echo "report-to-lead: thread $thread has $open open request(s), which would take a report as the answer; ${#files[@]} report(s) stay queued in $queue" >&2
  exit 1
fi
for file in "${files[@]}"; do
  if deliver "$file"; then
    rm -f -- "$file"
  else
    echo "report-to-lead: could not send $(basename "$file"); it and later reports stay queued in $queue" >&2
    exit 1
  fi
done
