# Instagram Reels Knowledge Graph

## Project
CLI + web dashboard that downloads Instagram reels, analyzes them with Gemini AI, and extracts a knowledge graph of entities and relationships.

## Commands
- `reels-kg run <url>` — full pipeline (ingest → download → analyze → extract → bridge)
- `reels-kg status` — pipeline stats
- `reels-kg entities` — list all entities

## Server & Deployment
- **Dashboard**: http://91.99.102.124:6360 (nginx proxy → port 6350)
- **Server path**: `/opt/reels-kg/` (managed by PM2 as `reels-kg`)
- **Server DB**: `/opt/reels-kg/brain.sqlite`
- **Local DB**: `~/.kronus/brain.sqlite`
- **SSH**: `root@91.99.102.124` (key: `~/.ssh/id_ed25519`)

## After Every Pipeline Run
Push the local DB and the reel thumbnails (made by `reels-kg run` in `./reel-thumbs`) to the server so the dashboard and the WMV Reels page stay in sync:
```bash
scp ~/.kronus/brain.sqlite root@91.99.102.124:/opt/reels-kg/brain.sqlite
rsync -a reel-thumbs/ root@91.99.102.124:/opt/reels-kg/reel-thumbs/
```

## Telegram reel intake (Kronus group "instagram_reels_analysis")
- Pull **every** Instagram / TikTok / X link out of the message (one message can hold many, one per line). When the message says "N messages arrived while you were busy", collect the links from all of them.
- Run them in **one** command: `reels-kg run <url1> <url2> …`, then the scp + rsync above **once**.
- Re-sending a link that failed earlier retries it automatically.
- Reply short: one line per link (`✅ display-name` or `❌ shortcode: one-line reason`), then `Reels page: http://91.99.102.124:6360/wmv/reels` (new reels appear there about a minute after the scp).
- If Claude hits its usage limit, say so in one line and offer to retry later (just re-send the links).
- Only call the WMV content API when Arpit says "copy for wmv", "wmv" or "script this" (see `~/.claude/rules/wmv-content.md`).

## Config
- `.env`: `REELS_LLM=claude` → analysis runs on **headless Claude Code** (`claude -p --model sonnet`, Arpit's subscription, no API key). Videos become 16 frames (ffmpeg) plus a local whisper.cpp transcript (`~/.cache/whisper-cpp/ggml-base.bin`); one Claude call answers all 9 analysis prompts, plus one for extraction. About 75 s per reel.
- `REELS_LLM=gemini` switches back to `GOOGLE_AI_STUDIO_KEY` (Kashify's free key, 20 requests/day; about 10 calls per reel).
- `APIFY_TOKEN` (Kashify's Apify) is used only when Instagram refuses the yt-dlp download (public posts, no login, about $0.003 per reel).
- Videos saved to `./videos/`

## Fix Applied
- Added `python-dotenv` to load `.env` file (was missing, causing API key not found error)
