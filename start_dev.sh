#!/usr/bin/env bash
set -Eeuo pipefail
cd "$(dirname "$(readlink -f "$0")")"

export APP_ENV=development
export HOST="${HOST:-127.0.0.1}"
export PORT="${PORT:-5000}"
if [[ -z "${SECRET_KEY:-}" ]]; then
  export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(48))')"
  echo "Generated a temporary development SECRET_KEY for this run."
fi

flask --app app db upgrade
exec python app.py
