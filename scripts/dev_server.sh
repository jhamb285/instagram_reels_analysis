#!/usr/bin/env bash
# Local WMV dev server on http://127.0.0.1:6399/wmv/ with a throwaway database.
# Builds a temp SQLite DB via scripts/backfill_ideas.py (real library_catalog.json + recovered scripts),
# empty placeholder .mp4 files so videos count as present, mock providers, auth off, no network keys.
# Never touches production paths or URLs. Stop with Ctrl-C (temp dir is removed).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${WMV_DEV_PORT:-6399}"
TMP="${WMV_DEV_DIR:-$(mktemp -d "${TMPDIR:-/tmp}/wmv-dev.XXXXXX")}"
mkdir -p "$TMP/library" "$TMP/media" "$TMP/thumbs"
cd "$ROOT"
PY="$ROOT/.venv/bin/python"

# Blank every key the repo .env (loaded by python-dotenv, which never overrides set vars) could supply.
export GOOGLE_AI_STUDIO_KEY="" GEMINI_API_KEY="" APIFY_TOKEN="" IG_ACCESS_TOKEN="" IG_USER_ID="" \
       FB_PAGE_ID="" FB_AD_ACCOUNT_ID="" WMV_API_TOKEN="${WMV_DEV_TOKEN:-}" WMV_LOGIN_HASH="" WMV_PUBLIC_BASE_URL="" \
       WMV_REELS_WATCH_DB=""
export WMV_DB_PATH="$TMP/wmv.sqlite" WMV_LIBRARY_DIR="$TMP/library" WMV_MEDIA_DIR="$TMP/media" \
       WMV_REEL_THUMBS_DIR="$TMP/thumbs" REELS_DB_PATH="$TMP/brain.sqlite" \
       WMV_MOCK_PROVIDERS=1 WMV_AUTH_DISABLED=1 WMV_WORKER=0 WMV_COOKIE_SECURE=false

"$PY" - "$TMP/library" <<'PYE'
import json, sys
from pathlib import Path
lib = Path(sys.argv[1])
cat = json.loads(Path("src/reels_kg/wmv/library_catalog.json").read_text())
for item in cat["items"]:
    if item.get("file"):
        (lib / item["file"]).touch()
PYE
"$PY" scripts/backfill_ideas.py --db "$TMP/wmv.sqlite" --library-dir "$TMP/library" > "$TMP/backfill.log" 2>&1 \
  || { tail -20 "$TMP/backfill.log"; exit 1; }
tail -1 "$TMP/backfill.log"

echo "WMV dev server: http://127.0.0.1:$PORT/wmv/ideas   (data in $TMP)"
cleanup() { [[ -z "${WMV_DEV_DIR:-}" ]] && rm -rf "$TMP"; }
trap cleanup EXIT
"$ROOT/.venv/bin/uvicorn" reels_kg.web.app:app --host 127.0.0.1 --port "$PORT" --app-dir "$ROOT/src"
