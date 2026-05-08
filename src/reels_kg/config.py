import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

GOOGLE_AI_STUDIO_KEY = os.environ.get("GOOGLE_AI_STUDIO_KEY", "")

MODEL_PRIMARY = "gemini-2.5-flash"
MODEL_FALLBACK = "gemini-2.0-flash"

DB_PATH = Path(os.environ.get("REELS_DB_PATH", "~/.kronus/brain.sqlite")).expanduser()

VIDEOS_DIR = Path(os.environ.get("REELS_VIDEOS_DIR", "./videos")).resolve()

MAX_VIDEO_SECONDS = 60
MAX_AUDIO_SECONDS = 30

API_DELAY_SECONDS = 5
API_MAX_RETRIES = 3
DEFAULT_MAX_TOKENS = 1024
