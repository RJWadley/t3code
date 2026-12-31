#!/usr/bin/env bash
set -eu
units="$HOME/.config/systemd/user"
mkdir -p "$units"
# Once the per-nightly cadence owns the builds (the marker), the old daily nightly is not scheduled again: it would be a second trigger.
jobs="nightly pull-mac"
if [ -e "$HOME/.local/share/t3-personal/cadence-owns-builds" ]; then jobs="pull-mac"; fi
for job in $jobs; do
  if [ "$job" = nightly ]; then schedule='*-*-* 03:30:00'; else schedule='*:0/15'; fi
  cat > "$units/t3-personal-$job.service" <<UNIT
[Unit]
Description=T3 private updates ($job)

[Service]
Type=oneshot
ExecStart=/bin/bash %h/Projects/t3code-personal/scripts/personal-release/$job.sh
TimeoutStartSec=3h
Nice=10
Environment=GIT_TERMINAL_PROMPT=0
UNIT
  cat > "$units/t3-personal-$job.timer" <<UNIT
[Unit]
Description=T3 private updates ($job)

[Timer]
OnCalendar=$schedule
Persistent=true

[Install]
WantedBy=timers.target
UNIT
done
systemctl --user daemon-reload
for job in $jobs; do systemctl --user enable --now "t3-personal-$job.timer"; done
