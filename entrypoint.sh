#!/usr/bin/env bash
# Container entrypoint: with no arguments, seed the volume (idempotent) and
# start the console. With arguments (e.g. `python /app/scripts/selftest.py`)
# exec the given command directly so `docker compose run --rm ...` works.
set -euo pipefail

if [ "$#" -gt 0 ]; then
  exec "$@"
fi

: "${ARTIFACT_ROOT:=/data}"
export ARTIFACT_ROOT

echo "[entrypoint] artifact root: ${ARTIFACT_ROOT}"
python /app/scripts/init_data.py

# Single worker (process) so the in-process project locks are authoritative;
# threads still give real concurrency for the long accounting walks.
exec gunicorn \
    --bind "0.0.0.0:8000" \
    --workers 1 \
    --threads 8 \
    --timeout 120 \
    --access-logfile - \
    --error-logfile - \
    "app.web:app"
