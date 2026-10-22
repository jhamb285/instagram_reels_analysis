import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

GOOGLE_AI_STUDIO_KEY = os.environ.get("GOOGLE_AI_STUDIO_KEY", "")

MODEL_PRIMARY = "gemini-2.5-flash"
MODEL_FALLBACK = "gemini-3.5-flash"  # gemini-2.0-flash is retired

DB_PATH = Path(os.environ.get("REELS_DB_PATH", "~/.kronus/brain.sqlite")).expanduser()

VIDEOS_DIR = Path(os.environ.get("REELS_VIDEOS_DIR", "./videos")).resolve()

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
