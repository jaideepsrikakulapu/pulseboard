#!/usr/bin/env bash
set -Eeuo pipefail
cd "$(dirname "$(readlink -f "$0")")"

RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
if ! [[ "$RETENTION_DAYS" =~ ^[0-9]+$ ]] || (( RETENTION_DAYS < 1 )); then
  echo "BACKUP_RETENTION_DAYS must be a positive integer." >&2
  exit 1
fi
mkdir -p backups
chmod 700 backups
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
file="backups/pulseboard-${stamp}.sql.gz"
tmp="${file}.partial"
trap 'rm -f "$tmp"' EXIT

docker compose exec -T postgres pg_dump --no-owner -U pulseboard -d pulseboard | gzip -9 > "$tmp"
gzip -t "$tmp"
mv "$tmp" "$file"
chmod 600 "$file"
sha256sum "$file" > "${file}.sha256"
chmod 600 "${file}.sha256"
find backups -type f \( -name 'pulseboard-*.sql.gz' -o -name 'pulseboard-*.sql.gz.sha256' \) -mtime "+${RETENTION_DAYS}" -delete
printf 'Verified database backup: %s\n' "$file"
printf 'Retention: %s days (copy backups off this VM for disaster recovery).\n' "$RETENTION_DAYS"
