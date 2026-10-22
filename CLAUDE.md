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
Push the local DB to the server so the dashboard stays in sync:
```bash
scp ~/.kronus/brain.sqlite root@91.99.102.124:/opt/reels-kg/brain.sqlite
```

## Telegram reel intake (Kronus group "instagram_reels_analysis")
- Pull **every** Instagram / TikTok / X link out of the message (one message can hold many, one per line). When the message says "N messages arrived while you were busy", collect the links from all of them.
- Run them in **one** command: `reels-kg run <url1> <url2> …`, then the scp above **once**.
- Re-sending a link that failed earlier retries it automatically.
- Reply short: one line per link (`✅ display-name` or `❌ shortcode: one-line reason`), then `Reels page: http://91.99.102.124:6360/wmv/reels` (new reels appear there about a minute after the scp).
- A 429 RESOURCE_EXHAUSTED means the free Gemini daily quota is used up: say so in one line and offer to retry tomorrow (just re-send the links).
- Only call the WMV content API when Arpit says "copy for wmv", "wmv" or "script this" (see `~/.claude/rules/wmv-content.md`).

## Config
- `.env`: `GOOGLE_AI_STUDIO_KEY` (Gemini; currently Kashify's free-tier key, 20 requests/day per model) and `APIFY_TOKEN` (Kashify's Apify, used only when yt-dlp is refused by Instagram)
- Model: `gemini-2.5-flash` (fallback: `gemini-3.5-flash`)
- Downloads: yt-dlp first; if Instagram refuses the anonymous download, the Apify instagram-scraper fallback fetches the public post (no login, about $0.003 per reel)
- Videos saved to `./videos/`

## Fix Applied
- Added `python-dotenv` to load `.env` file (was missing, causing API key not found error)
