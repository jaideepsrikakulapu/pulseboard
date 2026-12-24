#!/bin/sh
set -eu

# Apply versioned database migrations before accepting traffic.
flask --app app db upgrade

# Flask-SocketIO's threaded Gunicorn deployment uses one worker per instance.
# Deliberately omit the request URI from access logs: account-action tokens are
# carried in verification/reset URL paths and must not be written to logs.
exec gunicorn \
  --worker-class gthread \
  --workers 1 \
  --threads 100 \
  --timeout 60 \
  --graceful-timeout 30 \
  --keep-alive 5 \
  --access-logfile - \
  --access-logformat '%(h)s %(t)s %(s)s %(b)s %(D)s' \
  --error-logfile - \
  --bind 0.0.0.0:8000 \
  app:app
