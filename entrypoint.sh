#!/usr/bin/env bash
# Container entrypoint: seed the volume (idempotent), then start the console.
set -euo pipefail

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
