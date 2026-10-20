#!/usr/bin/env bash
# Start reels-kg (dashboard + /wmv content studio) behind nginx. Run by pm2 (deploy/ecosystem.config.js).
#   nginx :6360 → 127.0.0.1:6350 (this process). One worker: the WMV job queue and the login rate
#   limiter live in-process, so more workers would double-run jobs and split the limiter.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/reels-kg}"
cd "$APP_DIR"

# Secrets and settings (names in deploy/env.example). `set -a` exports everything it defines.
if [[ -f "$APP_DIR/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$APP_DIR/.env"
  set +a
else
  echo "start-wmv: $APP_DIR/.env not found (copy deploy/env.example and fill it in)" >&2
  exit 1
fi

export REELS_DB_PATH="${REELS_DB_PATH:-$APP_DIR/brain.sqlite}"
export WMV_DB_PATH="${WMV_DB_PATH:-$APP_DIR/wmv-content.sqlite}"
export WMV_MEDIA_DIR="${WMV_MEDIA_DIR:-$APP_DIR/wmv-media}"
export WMV_LIBRARY_DIR="${WMV_LIBRARY_DIR:-$APP_DIR/library}"
export WMV_WORKER="${WMV_WORKER:-1}"
# Served over plain http (no domain/TLS yet): the session cookie must not be Secure-only.
export WMV_COOKIE_SECURE="${WMV_COOKIE_SECURE:-false}"

if [[ -x "$APP_DIR/.venv/bin/uvicorn" ]]; then
  UVICORN="$APP_DIR/.venv/bin/uvicorn"
else
  UVICORN="$(command -v uvicorn)"
fi

# --proxy-headers + --forwarded-allow-ips: trust X-Forwarded-For from nginx on localhost only, so
# request.client (and the /wmv/login rate limit) sees the real visitor IP.
exec "$UVICORN" reels_kg.web.app:app \
  --host 127.0.0.1 --port "${WMV_PORT:-6350}" --workers 1 \
  --proxy-headers --forwarded-allow-ips=127.0.0.1
