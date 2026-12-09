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
# Open access: skip login and bearer checks entirely (off unless set).
WMV_AUTH_DISABLED = _bool("WMV_AUTH_DISABLED", False)
WMV_DB_PATH = _path("WMV_DB_PATH", "./wmv-content.sqlite")

# ── Auth ──
WMV_LOGIN_HASH = os.environ.get("WMV_LOGIN_HASH", "")  # bcrypt hash; empty = login refused
WMV_API_TOKEN = os.environ.get("WMV_API_TOKEN", "")  # bearer token for Kronus; empty = bearer refused
WMV_SESSION_SECRET = os.environ.get("WMV_SESSION_SECRET", "")  # empty = random per process
WMV_COOKIE_SECURE = _bool("WMV_COOKIE_SECURE", True)
WMV_SESSION_MAX_AGE = int(os.environ.get("WMV_SESSION_MAX_AGE", str(7 * 24 * 3600)))
LOGIN_RATE_LIMIT = 5  # attempts
LOGIN_RATE_WINDOW_SECONDS = 60
# Reverse proxies whose X-Forwarded-For we trust for the client IP (nginx on the same box).
WMV_TRUSTED_PROXIES = tuple(p.strip() for p in os.environ.get("WMV_TRUSTED_PROXIES", "127.0.0.1,::1").split(",")
                            if p.strip())

# ── LLM ──
WMV_GEMINI_MODEL = os.environ.get("WMV_GEMINI_MODEL", "gemini-3.5-flash")
WMV_DAILY_USD_CAP = _float("WMV_DAILY_USD_CAP", 3.0)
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

# ── P2/P3: reference pipeline, writer, worker ──
# Gemini key: GEMINI_API_KEY wins, else the reels-kg GOOGLE_AI_STUDIO_KEY.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_AI_STUDIO_KEY", "")
WMV_GEMINI_FALLBACK_MODEL = os.environ.get("WMV_GEMINI_FALLBACK_MODEL", "gemini-2.5-flash")
# Who answers the copy pipeline's AI calls (blueprint, script, style pick): "gemini" (API key) or "mac_claude"
# (queued in ai_requests and answered by `reels-kg wmv agent` on the Mac with headless Claude; see relay.py).
WMV_AI_PROVIDER = os.environ.get("WMV_AI_PROVIDER", "gemini").strip().lower()
WMV_RELAY_CLAIM_TIMEOUT = _float("WMV_RELAY_CLAIM_TIMEOUT", 600.0)  # seconds unclaimed before "Mac offline"
WMV_RELAY_ANSWER_TIMEOUT = _float("WMV_RELAY_ANSWER_TIMEOUT", 1500.0)  # seconds a claimed call may take
# Rough video token rate for cost logging when the API returns no usage metadata.
GEMINI_VIDEO_TOKENS_PER_SECOND = 300

# Kronus Telegram reels: the bot copies its reels-kg DB here after each reel; the worker re-imports on change.
WMV_REELS_WATCH_DB = os.environ.get("WMV_REELS_WATCH_DB", "")
WMV_REELS_WATCH_SECONDS = _float("WMV_REELS_WATCH_SECONDS", 60.0)
WMV_MEDIA_DIR = _path("WMV_MEDIA_DIR", "./wmv-media")
# P5 animation library: the slim 720p renders named in styles.yaml (served at /wmv/media/library/<file>).
WMV_LIBRARY_DIR = _path("WMV_LIBRARY_DIR",
                        "~/Desktop/WMV-AJ/AI_Video/wmv-hyperframes/videos/renders/vox2/slim")
# Saved reels page: one <shortcode>.jpg per imported reel (made by `reels-kg wmv reel-thumbs`),
# served at /wmv/media/reel-thumbs/<file>.
WMV_REEL_THUMBS_DIR = _path("WMV_REEL_THUMBS_DIR", "./reel-thumbs")
# Reference packs: every slide of a saved post (or eight frames of a reel) as <shortcode>/<NN>.jpg, made on the Mac by
# `reels-kg run` and rsynced here; served at /wmv/media/reel-refs/. The look sheet (look.py) is written from them.
WMV_REEL_REFS_DIR = _path("WMV_REEL_REFS_DIR", "./reel-refs")
WMV_MEDIA_MAX_BYTES = int(os.environ.get("WMV_MEDIA_MAX_BYTES", str(512 * 1024 * 1024)))
WMV_INLINE_MAX_BYTES = int(os.environ.get("WMV_INLINE_MAX_BYTES", str(20 * 1024 * 1024)))
REEL_HARD_MAX_SECONDS = 600  # Kashify: analyse in full up to 10 min, clip beyond
REEL_MAX_SECONDS = 90  # Kashify: longer than this gets a `long_reel` note

# Apify (ported from Kashify docs/VIRAL_ENGINE.md defaults)
APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "")
APIFY_BASE_URL = os.environ.get("APIFY_BASE_URL", "https://api.apify.com/v2")
APIFY_INSTAGRAM_POSTS_ACTOR = os.environ.get("APIFY_INSTAGRAM_POSTS_ACTOR", "apify/instagram-scraper")
APIFY_INSTAGRAM_PROFILE_ACTOR = os.environ.get("APIFY_INSTAGRAM_PROFILE_ACTOR", "apify/instagram-profile-scraper")
APIFY_POSTS_UNIT_COST_USD = _float("APIFY_POSTS_UNIT_COST_USD", 0.0027)
APIFY_PROFILE_UNIT_COST_USD = _float("APIFY_PROFILE_UNIT_COST_USD", 0.0026)
APIFY_RUN_TIMEOUT_SECONDS = int(os.environ.get("APIFY_RUN_TIMEOUT_SECONDS", "200"))
WMV_PROFILE_PULL_ITEMS = int(os.environ.get("WMV_PROFILE_PULL_ITEMS", "30"))
WMV_PROFILE_TOP_N = int(os.environ.get("WMV_PROFILE_TOP_N", "10"))
WMV_VIRAL_RATIO = _float("WMV_VIRAL_RATIO", 2.0)  # views / median views at or above this → viral_flag

# Guardrails (Kashify lib/viral/config.ts)
VIRAL_SIMILARITY_MAX_CONTAINMENT = _float("VIRAL_SIMILARITY_MAX_CONTAINMENT", 0.35)
VIRAL_SIMILARITY_MAX_LONGEST_RUN = 8
WMV_GUARDRAIL_RETRIES = 2  # attempts = 1 + retries

# Worker / mocks
WMV_WORKER = _bool("WMV_WORKER", False)
WMV_MOCK_PROVIDERS = _bool("WMV_MOCK_PROVIDERS", False)
WMV_WORDS_PER_SECOND = 2.6
BRAND_MD = Path(__file__).parent / "brand.md"
FIXTURES_DIR = Path(__file__).parent / "fixtures"

# ── Providers / idea discovery (P4) ──
MOCK_PROVIDERS = WMV_MOCK_PROVIDERS  # deterministic fake LLM; no network, no cost
IDEAS_CONCURRENCY = int(os.environ.get("WMV_IDEAS_CONCURRENCY", "4"))

# ── Publishing: post library items to Instagram and manage their ad budgets (publish.py) ──
IG_ACCESS_TOKEN = os.environ.get("IG_ACCESS_TOKEN", "")  # Page token; empty = publishing switched off
IG_USER_ID = os.environ.get("IG_USER_ID", "")
FB_PAGE_ID = os.environ.get("FB_PAGE_ID", "")
FB_AD_ACCOUNT_ID = os.environ.get("FB_AD_ACCOUNT_ID", "").removeprefix("act_")
META_GRAPH_VERSION = os.environ.get("META_GRAPH_VERSION", "v25.0")
# The address Meta's servers fetch carousel slides from, e.g. http://91.99.102.124:6360/wmv
WMV_PUBLIC_BASE_URL = os.environ.get("WMV_PUBLIC_BASE_URL", "").rstrip("/")
# Full-quality (1080p) renders, same file names as the library; a missing file falls back to the library copy.
WMV_MASTERS_DIR = _path("WMV_MASTERS_DIR", "./library-masters")
# Posting and budget changes ask for the WMV password even when WMV_AUTH_DISABLED opens the rest of the site.
# Set to true only if anyone who can reach the server may post and spend.
WMV_PUBLISH_OPEN = _bool("WMV_PUBLISH_OPEN", False)
WMV_BOOST_MIN_DAILY_INR = int(os.environ.get("WMV_BOOST_MIN_DAILY_INR", "100"))
WMV_BOOST_MAX_DAILY_INR = int(os.environ.get("WMV_BOOST_MAX_DAILY_INR", "500"))
WMV_BOOST_MAX_DAYS = int(os.environ.get("WMV_BOOST_MAX_DAYS", "14"))

# ── Video builder (Mac worker, docs/builder-api.md) ──
WMV_BUILD_DAILY_CAP = int(os.environ.get("WMV_BUILD_DAILY_CAP", "6"))  # renders per UTC day
WMV_BUILD_STALE_MINUTES = int(os.environ.get("WMV_BUILD_STALE_MINUTES", "20"))  # no heartbeat for this long: requeue
WMV_BUILD_MAX_ATTEMPTS = 2  # stale claims before a build fails
WMV_BUILD_MAX_ROUNDS = 3  # storyboard rounds for a new reel
# Pictures generated for content made from a reference (scripts/gen-image.py on the Mac): the service and the most
# pictures one piece may use. Sent to the Mac builder with each match build.
WMV_IMAGE_PROVIDER = os.environ.get("WMV_IMAGE_PROVIDER", "higgsfield").strip().lower()
WMV_IMAGE_CAP = int(os.environ.get("WMV_IMAGE_CAP", "24"))
WMV_IMAGE_LOW_CREDITS = int(os.environ.get("WMV_IMAGE_LOW_CREDITS", "60"))  # warn on the Ideas page below this balance
