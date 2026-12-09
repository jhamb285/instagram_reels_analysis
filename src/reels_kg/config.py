import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

GOOGLE_AI_STUDIO_KEY = os.environ.get("GOOGLE_AI_STUDIO_KEY", "")

MODEL_PRIMARY = "gemini-2.5-flash"
MODEL_FALLBACK = "gemini-3.5-flash"  # gemini-2.0-flash is retired

DB_PATH = Path(os.environ.get("REELS_DB_PATH", "~/.kronus/brain.sqlite")).expanduser()

VIDEOS_DIR = Path(os.environ.get("REELS_VIDEOS_DIR", "./videos")).resolve()
# One <shortcode>.jpg per reel for the WMV Reels page; rsync this folder to /opt/reels-kg/reel-thumbs
THUMBS_DIR = Path(os.environ.get("REELS_THUMBS_DIR", "./reel-thumbs")).resolve()
# Every slide of a post (or eight frames of a reel) per reel, as <shortcode>/<NN>.jpg; rsync to /opt/reels-kg/reel-refs
REFS_DIR = Path(os.environ.get("REELS_REFS_DIR", "./reel-refs")).resolve()

MAX_VIDEO_SECONDS = 60
MAX_AUDIO_SECONDS = 30

API_DELAY_SECONDS = 5
API_MAX_RETRIES = 3
DEFAULT_MAX_TOKENS = 1024

# Apify fallback for Instagram downloads yt-dlp can't fetch anonymously (no login needed)
APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "")
APIFY_BASE_URL = os.environ.get("APIFY_BASE_URL", "https://api.apify.com/v2")
APIFY_SCRAPER_ACTOR = os.environ.get("APIFY_SCRAPER_ACTOR", "apify~instagram-scraper")
APIFY_TIMEOUT_SECONDS = int(os.environ.get("APIFY_TIMEOUT_SECONDS", "180"))

# Model provider: "claude" = headless Claude Code on the logged-in subscription (no API key),
# "gemini" = GOOGLE_AI_STUDIO_KEY
REELS_LLM = os.environ.get("REELS_LLM", "gemini").strip().lower()
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "sonnet")
CLAUDE_TIMEOUT_SECONDS = int(os.environ.get("CLAUDE_TIMEOUT_SECONDS", "600"))
CLAUDE_MAX_FRAMES = int(os.environ.get("CLAUDE_MAX_FRAMES", "16"))
CLAUDE_MIN_FRAME_INTERVAL = float(os.environ.get("CLAUDE_MIN_FRAME_INTERVAL", "2"))
WHISPER_BIN = os.environ.get("WHISPER_BIN", "whisper-cli")
WHISPER_MODEL = Path(os.environ.get("WHISPER_MODEL", "~/.cache/whisper-cpp/ggml-base.bin")).expanduser()
