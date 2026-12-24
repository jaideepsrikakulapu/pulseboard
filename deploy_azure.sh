#!/usr/bin/env bash
set -Eeuo pipefail
cd "$(dirname "$(readlink -f "$0")")"

if [[ ! -f .env ]]; then
  echo "ERROR: .env not found. Start by copying .env.example to .env and configuring it."
  exit 1
fi
if ! command -v docker >/dev/null 2>&1; then
  echo "ERROR: Docker Engine is not installed. Follow the official Docker Ubuntu installation guide."
  exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
  echo "ERROR: Docker Compose plugin is not installed."
  exit 1
fi
if ! command -v curl >/dev/null 2>&1; then
  echo "ERROR: curl is required for the HTTPS readiness check. Install it with: sudo apt install curl"
  exit 1
fi

chmod 600 .env
python3 validate_env.py .env

# DNS must resolve before Caddy can obtain a public HTTPS certificate.
DOMAIN_VALUE="$(awk -F= '$1 == "DOMAIN" {print $2; exit}' .env | tr -d '\r')"
if ! getent ahosts "$DOMAIN_VALUE" >/dev/null 2>&1; then
  echo "ERROR: $DOMAIN_VALUE does not resolve. Add/update its DNS A record to this VM's public IP first."
  exit 1
fi

docker compose config --quiet

# If this is an update to an existing deployment, capture a verified DB backup
# before building or running migrations. First-time installs skip this step.
RUNNING_POSTGRES="$(docker compose ps --status running -q postgres 2>/dev/null || true)"
if [[ -n "$RUNNING_POSTGRES" ]]; then
  echo "Existing PostgreSQL detected; creating a verified pre-deployment backup..."
  ./backup_database.sh
fi

docker compose build --pull
docker compose up -d --remove-orphans

echo "Waiting for HTTPS readiness at https://${DOMAIN_VALUE}/api/ready ..."
if ! curl --fail --silent --show-error --retry 18 --retry-delay 5 --retry-all-errors --max-time 15 \
    --resolve "${DOMAIN_VALUE}:443:127.0.0.1" "https://${DOMAIN_VALUE}/api/ready"; then
  echo "ERROR: HTTPS readiness check failed. Recent application/proxy logs:"
  docker compose logs --tail=80 app caddy || true
  exit 1
fi
printf '\nDeployment and HTTPS readiness check succeeded.\n'
docker compose ps
