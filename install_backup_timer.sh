#!/usr/bin/env bash
set -Eeuo pipefail
SCRIPT_DIR="$(dirname "$(readlink -f "$0")")"
SERVICE_USER="${SUDO_USER:-${USER:-}}"

if [[ -z "$SERVICE_USER" || "$SERVICE_USER" == "root" ]]; then
  echo "Run this script with sudo from your normal deployment account, not from a root login." >&2
  exit 1
fi
if ! id -nG "$SERVICE_USER" | tr ' ' '\n' | grep -qx docker; then
  echo "User '$SERVICE_USER' must be in the docker group to run scheduled backups." >&2
  echo "Add it with: sudo usermod -aG docker $SERVICE_USER, then sign out and back in." >&2
  exit 1
fi

SERVICE_FILE="/etc/systemd/system/pulseboard-backup.service"
TIMER_FILE="/etc/systemd/system/pulseboard-backup.timer"

cat > "$SERVICE_FILE" <<UNIT
[Unit]
Description=PulseBoard PostgreSQL backup
Requires=docker.service
After=docker.service

[Service]
Type=oneshot
User=$SERVICE_USER
WorkingDirectory=$SCRIPT_DIR
ExecStart=$SCRIPT_DIR/backup_database.sh
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ReadWritePaths=$SCRIPT_DIR/backups
UNIT

cat > "$TIMER_FILE" <<'UNIT'
[Unit]
Description=Run PulseBoard database backup daily

[Timer]
OnCalendar=*-*-* 02:30:00
RandomizedDelaySec=15m
Persistent=true
Unit=pulseboard-backup.service

[Install]
WantedBy=timers.target
UNIT

install -d -m 700 -o "$SERVICE_USER" -g "$(id -gn "$SERVICE_USER")" "$SCRIPT_DIR/backups"
systemctl daemon-reload
systemctl enable --now pulseboard-backup.timer
printf 'Enabled daily PulseBoard backup timer for %s at 02:30 server local time.\n' "$SERVICE_USER"
systemctl list-timers pulseboard-backup.timer
