"""WMV settings. Everything comes from the environment (or `.env`); no secrets live in code.

Values are read at import time, but every consumer looks them up as `config.X` at call
time, so tests (and a running server) can override them by patching this module.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _path(env: str, default: str) -> Path:
    return Path(os.environ.get(env, default)).expanduser()


def _float(env: str, default: float) -> float:
    try:
        return float(os.environ.get(env, default))
    except ValueError:
        return default


def _bool(env: str, default: bool) -> bool:
    raw = os.environ.get(env)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


# ── Storage ──
WMV_DB_PATH = _path("WMV_DB_PATH", "./wmv-content.sqlite")

# ── Auth ──
WMV_LOGIN_HASH = os.environ.get("WMV_LOGIN_HASH", "")  # bcrypt hash; empty = login refused
WMV_API_TOKEN = os.environ.get("WMV_API_TOKEN", "")  # bearer token for Kronus; empty = bearer refused
WMV_SESSION_SECRET = os.environ.get("WMV_SESSION_SECRET", "")  # empty = random per process
WMV_COOKIE_SECURE = _bool("WMV_COOKIE_SECURE", True)
WMV_SESSION_MAX_AGE = int(os.environ.get("WMV_SESSION_MAX_AGE", str(7 * 24 * 3600)))
LOGIN_RATE_LIMIT = 5  # attempts
LOGIN_RATE_WINDOW_SECONDS = 60

# ── LLM ──
WMV_GEMINI_MODEL = os.environ.get("WMV_GEMINI_MODEL", "gemini-2.5-flash")
WMV_DAILY_USD_CAP = _float("WMV_DAILY_USD_CAP", 2.0)
# Rough Gemini Flash text pricing used only for the soft daily cap (USD per 1M tokens).
GEMINI_USD_PER_M_INPUT = _float("WMV_GEMINI_USD_PER_M_INPUT", 0.30)
GEMINI_USD_PER_M_OUTPUT = _float("WMV_GEMINI_USD_PER_M_OUTPUT", 2.50)
EXTRACT_REVIEW_THRESHOLD = 0.6

# ── Source roots (local Mac defaults) ──
MARKETING_ROOT = _path("WMV_MARKETING_ROOT", "~/Desktop/WMV-AJ/marketing")
HYPERFRAMES_ROOT = _path("WMV_HYPERFRAMES_ROOT", "~/Desktop/WMV-AJ/AI_Video/wmv-hyperframes")
SKILLS_ROOT = _path("WMV_SKILLS_ROOT", "~/.claude/skills")
MEMORY_FILE = _path(
    "WMV_MEMORY_FILE",
    "~/.claude/projects/-Users-arpitjhamb-Desktop-WMV-AJ-AI-Video/memory/wmv-video-engine-hyperframes.md",
)
REELS_SOURCE_DB = _path("WMV_REELS_SOURCE_DB", "~/.kronus/brain.sqlite")

STYLES_YAML = Path(__file__).parent / "styles.yaml"
STATIC_DIR = Path(__file__).parent / "static"

# ── Providers / idea discovery (P4) ──
MOCK_PROVIDERS = os.getenv("WMV_MOCK_PROVIDERS") == "1"  # deterministic fake LLM; no network, no cost
IDEAS_CONCURRENCY = int(os.environ.get("WMV_IDEAS_CONCURRENCY", "4"))
