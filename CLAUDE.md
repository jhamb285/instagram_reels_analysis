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

## Config
- API key: `GOOGLE_AI_STUDIO_KEY` in `.env`
- Model: `gemini-2.5-flash` (fallback: `gemini-2.0-flash`)
- Videos saved to `./videos/`

## Fix Applied
- Added `python-dotenv` to load `.env` file (was missing, causing API key not found error)
