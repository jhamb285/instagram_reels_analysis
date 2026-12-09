"""Post library items to Instagram and manage the ad budget behind them.

Posting uses the Instagram Graph API with the Page token in IG_ACCESS_TOKEN: a reel is uploaded from the
server's own file, a carousel is fetched by Meta from a signed, short-lived URL on this server.
Budgets use the Marketing API on FB_AD_ACCOUNT_ID: a boost is one paused campaign with one ad set
(audience, daily budget, end date) and, when Meta allows it, one ad made from the Instagram post.

A boost can be given a start time. Created with activate=True it is switched on straight away and Meta
starts delivering (and charging) at that time; otherwise it stays paused until someone switches it on.
If Meta refuses the ad (it did while the app was unpublished), the boost is kept as "needs_ad": campaign
and ad set exist and are paused, and the ad is attached by hand in Ads Manager.

A reel can be posted as a trial reel (shown to non-followers first). "manual" leaves it a trial until it is
shared to everyone by hand in the Instagram app; "auto" lets Instagram share it when it performs well.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from . import config, ideas_store, library
from .db import WMVDB

CAPTION_MAX_CHARS = 2200  # Instagram's limit
HASHTAG_MAX = 30
CAROUSEL_MIN_SLIDES = 2
CAROUSEL_MAX_SLIDES = 10
POLL_SECONDS = 5.0
POLL_LIMIT_SECONDS = 600.0
MEDIA_URL_TTL_SECONDS = 3600
STALE_POST_SECONDS = 20 * 60  # a post still "in progress" after this was cut off by a restart
PAISE = 100
IN_PROGRESS = ("queued", "uploading", "processing")
KINDS = ("video", "carousel")
TRIAL_STRATEGIES = {"manual": "MANUAL", "auto": "SS_PERFORMANCE"}
START_MIN_LEAD = timedelta(minutes=10)
START_MAX_LEAD = timedelta(days=30)
SITE = "https://wheresmyvibe.com"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ig_posts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    item_key    TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    city        TEXT NOT NULL DEFAULT '',
    style       TEXT NOT NULL DEFAULT '',
    hook        TEXT NOT NULL DEFAULT '',
    caption     TEXT NOT NULL,
    quality     TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL,
    error       TEXT NOT NULL DEFAULT '',
    ig_media_id TEXT NOT NULL DEFAULT '',
    permalink   TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ig_posts_item ON ig_posts(kind, item_key);
CREATE TABLE IF NOT EXISTS ad_boosts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id     INTEGER,
    ig_media_id TEXT NOT NULL,
    audience    TEXT NOT NULL,
    daily_inr   INTEGER NOT NULL,
    days        INTEGER NOT NULL,
    link        TEXT NOT NULL,
    campaign_id TEXT NOT NULL DEFAULT '',
    adset_id    TEXT NOT NULL DEFAULT '',
    ad_id       TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL,
    error       TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
"""
# Columns added after the tables first shipped: (table, column, definition).
_ADDED_COLUMNS = (("ig_posts", "trial", "TEXT NOT NULL DEFAULT ''"),
                  ("ad_boosts", "start_at", "TEXT NOT NULL DEFAULT ''"),
                  ("ad_boosts", "end_at", "TEXT NOT NULL DEFAULT ''"))

# Meta targeting IDs, looked up on 2026-11-24 (marketing/strategy/META_AUDIENCES.md).
CITY_KEYS = {"dubai": "368", "bangalore": "1017930"}
CITY_RADIUS_KM = 25
INTERESTS = {
    "nightclubs": ("6003361714600", "Nightclubs"), "nightlife": ("6003375995381", "Nightlife"),
    "edm": ("6003155409305", "Electronic dance music"), "techno": ("6002911345572", "Techno"),
    "concerts": ("6002970406974", "Concerts"), "festivals": ("6003108826384", "Music festivals"),
    "comedy": ("6003273904571", "Stand-up comedy"), "brunch": ("6003531191998", "Brunch"),
    "karaoke": ("6003347246474", "Karaoke"), "bars": ("6003156321008", "Bars"),
    "cocktail": ("6002931949762", "Cocktail"),
}
LIVES_ABROAD = ("6015559470583", "Lives abroad")
RECENTLY_MOVED = ("6003054185372", "Recently moved")
_SCENES = (("clubbing", "Clubbing & electronic", ("nightclubs", "nightlife", "edm", "techno")),
           ("livemusic", "Live music", ("concerts", "festivals")), ("comedy", "Comedy", ("comedy",)),
           ("brunch", "Brunch", ("brunch",)), ("karaoke", "Karaoke", ("karaoke",)),
           ("bars", "Bars & cocktails", ("bars", "cocktail")))
_CITY_LABELS = {"dubai": "Dubai", "bangalore": "Bangalore"}


def _audiences() -> dict[str, dict]:
    out = {
        "dubai_afterwork": {"label": "Dubai · After-work professionals", "cities": ["dubai"], "ages": (25, 38)},
        "dubai_newcomers": {"label": "Dubai · Newcomers & expats", "cities": ["dubai"], "ages": (22, 35),
                            "behaviors": [LIVES_ABROAD], "life_events": [RECENTLY_MOVED]},
        "bangalore_youngpros": {"label": "Bangalore · Young professionals", "cities": ["bangalore"], "ages": (22, 32)},
        "both_budget": {"label": "Dubai + Bangalore · Free & budget seekers", "cities": ["dubai", "bangalore"],
                        "ages": (21, 27)},
    }
    for city, city_label in _CITY_LABELS.items():
        for key, label, interests in _SCENES:
            out[f"{city}_{key}"] = {"label": f"{city_label} · {label}", "cities": [city], "ages": (21, 40),
                                    "interests": [INTERESTS[i] for i in interests]}
    return out


AUDIENCES = _audiences()


class PublishError(RuntimeError):
    """A publishing step failed; the message is safe to show on the page."""


# ── Meta Graph API ──

_transport: httpx.BaseTransport | None = None  # tests swap in an httpx.MockTransport


def configured() -> bool:
    return bool(config.IG_ACCESS_TOKEN and config.IG_USER_ID)


def ads_configured() -> bool:
    return bool(configured() and config.FB_AD_ACCOUNT_ID and config.FB_PAGE_ID)


def _graph_url(path: str) -> str:
    return f"https://graph.facebook.com/{config.META_GRAPH_VERSION}/{path.lstrip('/')}"


def _meta_message(status: int, body: str) -> str:
    try:
        reply = json.loads(body)
        problem = reply.get("error") or reply.get("debug_info") or {}  # the upload host answers with debug_info
    except (json.JSONDecodeError, AttributeError):
        return f"Meta answered {status}"
    text = problem.get("error_user_msg") or problem.get("message") or f"Meta answered {status}"
    return text.replace(config.IG_ACCESS_TOKEN or "\0", "<token>")


def graph(method: str, path: str = "", params: dict | None = None, *, url: str | None = None,
          headers: dict | None = None, content: bytes | None = None, timeout: float = 120.0) -> dict:
    """One Graph API call. The token goes in the request, never in an error message."""
    if not configured():
        raise PublishError("Publishing is not set up on this server (IG_ACCESS_TOKEN / IG_USER_ID missing).")
    target = url or _graph_url(path)
    fields = {k: v if isinstance(v, str) else json.dumps(v) for k, v in (params or {}).items()}
    if url is None:
        fields["access_token"] = config.IG_ACCESS_TOKEN
    try:
        with httpx.Client(transport=_transport, timeout=timeout) as client:
            if method == "GET":
                response = client.get(target, params=fields, headers=headers)
            elif content is not None:
                response = client.post(target, content=content, headers=headers)
            else:
                response = client.post(target, data=fields, headers=headers)
    except httpx.HTTPError as error:
        raise PublishError(f"Could not reach Meta ({type(error).__name__}).") from None
    if response.status_code >= 400:
        raise PublishError(_meta_message(response.status_code, response.text))
    try:
        return response.json()
    except ValueError:
        raise PublishError("Meta sent a reply that is not JSON.") from None


# ── Storage ──

def ensure_schema(db: WMVDB) -> None:
    db.conn.executescript(_SCHEMA)
    for table, column, definition in _ADDED_COLUMNS:
        have = {row[1] for row in db.conn.execute(f"PRAGMA table_info({table})")}  # noqa: S608 (fixed names)
        if column not in have:
            db.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")  # noqa: S608
    db.conn.commit()


def _now() -> float:
    return time.time()


def _row(db: WMVDB, table: str, row_id: int) -> dict | None:
    row = db.conn.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone()  # noqa: S608 (fixed names)
    return dict(row) if row else None


def _update(db: WMVDB, table: str, row_id: int, **fields: object) -> None:
    fields["updated_at"] = _now()
    names = ", ".join(f"{k}=?" for k in fields)
    db.conn.execute(f"UPDATE {table} SET {names} WHERE id=?", (*fields.values(), row_id))  # noqa: S608
    db.conn.commit()


def get_post(db: WMVDB, post_id: int) -> dict | None:
    ensure_schema(db)
    return _row(db, "ig_posts", post_id)


def _fail_stale_posts(db: WMVDB) -> None:
    cutoff = _now() - STALE_POST_SECONDS
    marks = ",".join("?" * len(IN_PROGRESS))
    db.conn.execute(
        f"UPDATE ig_posts SET status='failed', updated_at=?, "  # noqa: S608
        f"error='The server restarted while this was posting. Check Instagram before posting it again.' "
        f"WHERE status IN ({marks}) AND updated_at < ?", (_now(), *IN_PROGRESS, cutoff))
    db.conn.commit()


def posts_by_item(db: WMVDB) -> dict[str, dict]:
    """The latest post of every item, keyed 'video:<file>' or 'carousel:<id>'."""
    ensure_schema(db)
    _fail_stale_posts(db)
    rows = db.conn.execute("SELECT * FROM ig_posts ORDER BY id").fetchall()
    return {f"{r['kind']}:{r['item_key']}": dict(r) for r in rows}


def post_summary(post: dict) -> dict:
    return {"id": post["id"], "status": post["status"], "permalink": post["permalink"]}


def list_posts(db: WMVDB, limit: int = 200) -> list[dict]:
    """Every post made from the site, newest first, each with the boosts created for it."""
    ensure_schema(db)
    _fail_stale_posts(db)
    posts = [dict(r) for r in db.conn.execute("SELECT * FROM ig_posts ORDER BY id DESC LIMIT ?", (limit,))]
    boosts: dict[int, list[dict]] = {}
    for row in db.conn.execute("SELECT id, post_id, audience, daily_inr, days, campaign_id, status, start_at, end_at "
                               "FROM ad_boosts WHERE post_id IS NOT NULL ORDER BY id"):
        boosts.setdefault(row["post_id"], []).append(dict(row))
    for post in posts:
        post["boosts"] = boosts.get(post["id"], [])
    return posts


def post_for_output(posts: dict[str, dict], kind: str, key: str, city: str = "") -> dict | None:
    """The post summary for an idea output, or None. A carousel post that names another city is not this output's."""
    post = posts.get(f"{kind}:{key}")
    if post is None or (kind == "carousel" and city and post["city"] and post["city"] != city):
        return None
    return post_summary(post)


# ── What gets posted ──

def check_caption(caption: str) -> str:
    text = caption.strip()
    if not text:
        raise PublishError("Write a caption first.")
    if len(text) > CAPTION_MAX_CHARS:
        raise PublishError(f"The caption is {len(text)} characters; Instagram allows {CAPTION_MAX_CHARS}.")
    if len(re.findall(r"(?<!\w)#\w+", text)) > HASHTAG_MAX:
        raise PublishError(f"Instagram allows {HASHTAG_MAX} hashtags.")
    return text


def resolve_video(name: str) -> tuple[Path, str]:
    """The file to upload and where it came from: "master" (the full-quality render in the masters folder) when
    the server has one, else "library copy" (the file in the library folder, whatever resolution it was saved at)."""
    path = library.video_path(name)
    if path is None:
        raise PublishError(f"Not a library video: {name}")
    master = config.WMV_MASTERS_DIR / path.name
    if master.is_file():
        return master, "master"
    return path, "library copy"


def _media_secret() -> bytes:
    return (config.WMV_SESSION_SECRET or _fallback_secret).encode()


_fallback_secret = secrets.token_urlsafe(32)


def sign_media(expires: int, cid: str, city: str, style: str, name: str) -> str:
    message = f"{expires}:{cid}/{city}/{style}/{name}".encode()
    return hmac.new(_media_secret(), message, hashlib.sha256).hexdigest()[:40]


def valid_media_signature(expires: int, signature: str, cid: str, city: str, style: str, name: str) -> bool:
    if expires < _now():
        return False
    return hmac.compare_digest(signature, sign_media(expires, cid, city, style, name))


def public_slide_url(cid: str, city: str, style: str, name: str) -> str:
    if not config.WMV_PUBLIC_BASE_URL:
        raise PublishError("WMV_PUBLIC_BASE_URL is not set, so Instagram cannot fetch the slides.")
    expires = int(_now()) + MEDIA_URL_TTL_SECONDS
    signature = sign_media(expires, cid, city, style, name)
    return f"{config.WMV_PUBLIC_BASE_URL}/media/pub/{expires}/{signature}/{cid}/{city}/{style}/{name}"


def carousel_slides(cid: str, city: str, style: str, hook: str) -> list[Path]:
    """The still slides in posting order, chosen cover first."""
    parts = library.carousel_zip_parts(cid, city, style, hook, "none")
    if parts is None:
        raise PublishError("That carousel, city, style or cover does not exist.")
    slides = [path for _name, path in parts[0]]
    if not CAROUSEL_MIN_SLIDES <= len(slides) <= CAROUSEL_MAX_SLIDES:
        raise PublishError(f"A carousel needs {CAROUSEL_MIN_SLIDES} to {CAROUSEL_MAX_SLIDES} slides; "
                           f"this one has {len(slides)}.")
    return slides


def default_caption(kind: str, key: str, city: str = "", style: str = "", hook: str = "a") -> str:
    if kind != "carousel":
        return ""
    parts = library.carousel_zip_parts(key, city, style, hook, "none")
    return parts[1].strip() if parts else ""


# ── Posting ──

def _spawn(post_id: int) -> None:
    threading.Thread(target=_run_post, args=(post_id,), daemon=True, name=f"ig-post-{post_id}").start()


def start_post(db: WMVDB, kind: str, key: str, caption: str, *, title: str = "", city: str = "",
               style: str = "", hook: str = "", again: bool = False, trial: str = "") -> dict:
    """Validate, record and start one post. The upload runs in the background; poll get_post()."""
    if not configured():
        raise PublishError("Publishing is not set up on this server.")
    if kind not in KINDS:
        raise PublishError("Only videos and carousels can be posted.")
    if trial and trial not in TRIAL_STRATEGIES:
        raise PublishError("A trial reel is either 'manual' or 'auto'.")
    if trial and kind != "video":
        raise PublishError("Only reels can be posted as a trial.")
    text = check_caption(caption)
    quality = ""
    if kind == "video":
        quality = resolve_video(key)[1]
    else:
        carousel_slides(key, city, style, hook)
        public_slide_url(key, city, style, "01.jpg")  # fails early when the public address is not set
    ensure_schema(db)
    _fail_stale_posts(db)
    earlier = db.conn.execute("SELECT status FROM ig_posts WHERE kind=? AND item_key=? ORDER BY id DESC LIMIT 1",
                              (kind, key)).fetchone()
    if earlier and earlier["status"] in IN_PROGRESS:
        raise PublishError("This one is already being posted.")
    if earlier and earlier["status"] == "published" and not again:
        raise PublishError("This one is already on Instagram. Confirm to post it again.")
    now = _now()
    cursor = db.conn.execute(
        "INSERT INTO ig_posts(kind, item_key, title, city, style, hook, caption, quality, status, trial, "
        "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (kind, key, title[:200], city, style, hook, text, quality, "queued", trial, now, now))
    db.conn.commit()
    post_id = int(cursor.lastrowid)
    _spawn(post_id)
    return get_post(db, post_id) or {}


def _wait_until_ready(container_id: str) -> None:
    deadline = time.monotonic() + POLL_LIMIT_SECONDS
    while True:
        reply = graph("GET", container_id, {"fields": "status_code,status"})
        status = reply.get("status_code")
        if status == "FINISHED":
            return
        if status in ("ERROR", "EXPIRED"):
            raise PublishError(f"Instagram rejected the media: {reply.get('status') or status}")
        if time.monotonic() >= deadline:
            raise PublishError("Instagram is still processing the media. Check Instagram before posting it again.")
        time.sleep(POLL_SECONDS)


def _reel_container(post: dict) -> str:
    video, _quality = resolve_video(post["item_key"])
    fields: dict = {"media_type": "REELS", "caption": post["caption"], "share_to_feed": "true",
                    "upload_type": "resumable"}
    if post.get("trial"):
        fields["trial_params"] = {"graduation_strategy": TRIAL_STRATEGIES[post["trial"]]}
    container = graph("POST", f"{config.IG_USER_ID}/media", fields)
    size = video.stat().st_size
    # The upload host sometimes answers 400 "Request processing failed" for a file it has in fact taken
    # (seen 2026-11-28 on a 69 MB master: the container still went to FINISHED). So an upload error is not
    # final: the container's own status, read by _wait_until_ready, decides.
    try:
        reply = graph("POST", url=container["uri"], content=video.read_bytes(), timeout=600.0,
                      headers={"Authorization": f"OAuth {config.IG_ACCESS_TOKEN}", "offset": "0",
                               "file_size": str(size), "Content-Type": "application/octet-stream"})
        doubt = "" if reply.get("success") else "Instagram did not accept the video upload."
    except PublishError as error:
        doubt = f"Instagram did not accept the video upload ({error})."
    if doubt:
        try:
            _wait_until_ready(str(container["id"]))
        except PublishError as error:
            raise PublishError(f"{doubt} {error}") from None
    return container["id"]


def _carousel_container(post: dict) -> str:
    children = []
    for slide in carousel_slides(post["item_key"], post["city"], post["style"], post["hook"]):
        url = public_slide_url(post["item_key"], post["city"], post["style"], slide.name)
        child = graph("POST", f"{config.IG_USER_ID}/media", {"image_url": url, "is_carousel_item": "true"})
        _wait_until_ready(child["id"])
        children.append(child["id"])
    container = graph("POST", f"{config.IG_USER_ID}/media",
                      {"media_type": "CAROUSEL", "children": ",".join(children), "caption": post["caption"]})
    return container["id"]


def _run_post(post_id: int) -> None:
    db = WMVDB(config.WMV_DB_PATH)
    try:
        post = get_post(db, post_id)
        if post is None or post["status"] != "queued":
            return
        _update(db, "ig_posts", post_id, status="uploading")
        container_id = _reel_container(post) if post["kind"] == "video" else _carousel_container(post)
        _update(db, "ig_posts", post_id, status="processing")
        _wait_until_ready(container_id)
        published = graph("POST", f"{config.IG_USER_ID}/media_publish", {"creation_id": container_id})
        media_id = str(published["id"])
        _update(db, "ig_posts", post_id, status="published", ig_media_id=media_id)
        # Written here, by the thread that finished the post, so the stage is right even if nobody is reading.
        try:
            ideas_store.mark_posted(db, post["kind"], post["item_key"])
        except Exception:  # noqa: BLE001 - the post is live; a stage bookkeeping error must not mark it failed
            pass
        link = graph("GET", media_id, {"fields": "permalink"})
        _update(db, "ig_posts", post_id, permalink=link.get("permalink", ""))
    except PublishError as error:
        _update(db, "ig_posts", post_id, status="failed", error=str(error)[:500])
    except Exception as error:  # noqa: BLE001 - the row must not stay "in progress"
        _update(db, "ig_posts", post_id, status="failed", error=f"Unexpected error: {type(error).__name__}")
    finally:
        db.close()


# ── Budgets ──

def audience_list() -> list[dict]:
    return [{"key": key, "label": a["label"], "ages": list(a["ages"]), "cities": a["cities"],
             "link": audience_link(a)} for key, a in AUDIENCES.items()]


def audience_link(audience: dict) -> str:
    cities = audience["cities"]
    return f"{SITE}/{cities[0]}" if len(cities) == 1 else SITE


def targeting_spec(key: str) -> dict:
    audience = AUDIENCES.get(key)
    if audience is None:
        raise PublishError(f"Unknown audience: {key}")
    spec: dict = {
        "age_min": audience["ages"][0], "age_max": audience["ages"][1],
        "geo_locations": {"cities": [{"key": CITY_KEYS[c], "radius": CITY_RADIUS_KM, "distance_unit": "kilometer"}
                                     for c in audience["cities"]],
                          "location_types": ["home", "recent"]},
        "publisher_platforms": ["instagram"],
        # The age range is a hard limit (nightlife content, 21+), so Meta's audience expansion stays off.
        "targeting_automation": {"advantage_audience": 0},
    }
    group = {field: [{"id": i, "name": n} for i, n in audience[field]]
             for field in ("interests", "behaviors", "life_events") if audience.get(field)}
    if group:
        spec["flexible_spec"] = [group]  # one group: any of these
    return spec


def check_budget(daily_inr: int, days: int) -> None:
    low, high = config.WMV_BOOST_MIN_DAILY_INR, config.WMV_BOOST_MAX_DAILY_INR
    if not low <= daily_inr <= high:
        raise PublishError(f"Daily budget must be between ₹{low} and ₹{high}.")
    if not 1 <= days <= config.WMV_BOOST_MAX_DAYS:
        raise PublishError(f"A boost runs 1 to {config.WMV_BOOST_MAX_DAYS} days.")


def _account() -> str:
    if not ads_configured():
        raise PublishError("Ad budgets are not set up on this server (FB_AD_ACCOUNT_ID / FB_PAGE_ID missing).")
    return f"act_{config.FB_AD_ACCOUNT_ID}"


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")


def parse_start(text: str | None) -> datetime | None:
    """A boost's start time from the page: ISO 8601 with a UTC offset, 10 minutes to 30 days ahead. Empty = now."""
    if not text or not text.strip():
        return None
    try:
        moment = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        raise PublishError("The start time is not a date and time I can read.") from None
    if moment.tzinfo is None:
        raise PublishError("The start time needs a time zone.")
    lead = moment - datetime.now(timezone.utc)
    if lead < START_MIN_LEAD:
        raise PublishError("The start time must be at least 10 minutes from now. Leave it empty to start now.")
    if lead > START_MAX_LEAD:
        raise PublishError("The start time can be at most 30 days ahead.")
    return moment.astimezone(timezone.utc)


def _meta_time(text: str) -> datetime | None:
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S%z")
    except (TypeError, ValueError):
        return None


def campaign_phase(status: str, adsets: list[dict], now: datetime | None = None) -> str:
    """Where a campaign is in its life: scheduled, running, paused or finished."""
    now = now or datetime.now(timezone.utc)
    starts = [t for t in (_meta_time(s.get("start_time", "")) for s in adsets) if t]
    ends = [t for t in (_meta_time(s.get("end_time", "")) for s in adsets) if t]
    if ends and len(ends) == len(adsets) and max(ends) <= now:
        return "finished"
    if status != "ACTIVE" or not any(s.get("status") == "ACTIVE" for s in adsets):
        return "paused"
    if starts and min(starts) > now:
        return "scheduled"
    return "running"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:40] or "post"


def create_boost(db: WMVDB, ig_media_id: str, audience_key: str, daily_inr: int, days: int,
                 *, post_id: int | None = None, title: str = "", start_at: str | None = None,
                 activate: bool = False) -> dict:
    """One campaign + ad set + ad for an Instagram post, starting now or at start_at and running `days` days.
    It is left paused unless activate is set; an activated boost with a later start spends nothing until then."""
    account = _account()
    scheduled = parse_start(start_at)
    if not re.fullmatch(r"\d{5,25}", ig_media_id):
        raise PublishError("That is not an Instagram media ID.")
    check_budget(daily_inr, days)
    targeting = targeting_spec(audience_key)
    audience = AUDIENCES[audience_key]
    link = audience_link(audience)
    name = f"WMV | {title.strip() or 'Post ' + ig_media_id} | {audience['label']}"[:200]
    ensure_schema(db)
    now = _now()
    cursor = db.conn.execute(
        "INSERT INTO ad_boosts(post_id, ig_media_id, audience, daily_inr, days, link, status, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)", (post_id, ig_media_id, audience_key, daily_inr, days, link, "creating", now, now))
    db.conn.commit()
    boost_id = int(cursor.lastrowid)
    try:
        campaign = graph("POST", f"{account}/campaigns", {
            "name": name, "objective": "OUTCOME_TRAFFIC", "status": "PAUSED", "special_ad_categories": [],
            "is_adset_budget_sharing_enabled": "false"})
        _update(db, "ad_boosts", boost_id, campaign_id=str(campaign["id"]))
        start = scheduled or datetime.now(timezone.utc)
        end = start + timedelta(days=days)
        _update(db, "ad_boosts", boost_id, start_at=_iso(start), end_at=_iso(end))
        adset = graph("POST", f"{account}/adsets", {
            "name": audience["label"], "campaign_id": str(campaign["id"]), "status": "PAUSED",
            "daily_budget": str(daily_inr * PAISE), "billing_event": "IMPRESSIONS",
            "optimization_goal": "LINK_CLICKS", "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
            "destination_type": "WEBSITE", "targeting": targeting,
            "start_time": _iso(start), "end_time": _iso(end)})
        _update(db, "ad_boosts", boost_id, adset_id=str(adset["id"]))
    except PublishError as error:
        _update(db, "ad_boosts", boost_id, status="failed", error=str(error)[:500])
        raise
    tags = f"utm_source=ig&utm_medium=paid&utm_campaign={_slug(title or ig_media_id)}&utm_content={audience_key}"
    try:
        creative = graph("POST", f"{account}/adcreatives", {
            "name": name, "object_id": config.FB_PAGE_ID, "instagram_user_id": config.IG_USER_ID,
            "source_instagram_media_id": ig_media_id, "url_tags": tags,
            "call_to_action": {"type": "LEARN_MORE", "value": {"link": link}}})
        ad = graph("POST", f"{account}/ads", {"name": name, "adset_id": str(adset["id"]), "status": "ACTIVE",
                                              "creative": {"creative_id": str(creative["id"])}})
        _update(db, "ad_boosts", boost_id, ad_id=str(ad["id"]), status="ready")
    except PublishError as error:
        _update(db, "ad_boosts", boost_id, status="needs_ad", error=str(error)[:500])
        return _row(db, "ad_boosts", boost_id) or {}
    if activate:
        try:
            graph("POST", str(campaign["id"]), {"status": "ACTIVE"})
            graph("POST", str(adset["id"]), {"status": "ACTIVE"})
            _update(db, "ad_boosts", boost_id, status="active")
        except PublishError as error:
            _update(db, "ad_boosts", boost_id, error=f"Created but not switched on: {error}"[:500])
    return _row(db, "ad_boosts", boost_id) or {}


def _own(object_id: str) -> None:
    """Refuse to touch a campaign or ad set that is not in this ad account."""
    if not re.fullmatch(r"\d{5,25}", object_id):
        raise PublishError("That is not a campaign or ad set ID.")
    owner = graph("GET", object_id, {"fields": "account_id"}).get("account_id")
    if str(owner) != config.FB_AD_ACCOUNT_ID:
        raise PublishError("That campaign is not in the WMV ad account.")


_CAMPAIGN_FIELDS = (
    "id,name,status,effective_status,created_time,"
    "adsets.limit(10){id,name,status,effective_status,daily_budget,start_time,end_time,"
    "ads.limit(10){id,name,effective_status}},"
    "insights.date_preset(maximum){spend,impressions,reach,inline_link_clicks}")


def _number(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def campaigns(db: WMVDB) -> list[dict]:
    """Every live campaign in the ad account with budget, dates, delivery and whether it still needs its ad."""
    account = _account()
    reply = graph("GET", f"{account}/campaigns", {"fields": _CAMPAIGN_FIELDS, "limit": "50"})
    ensure_schema(db)
    boosts = {r["campaign_id"]: dict(r) for r in db.conn.execute("SELECT * FROM ad_boosts WHERE campaign_id != ''")}
    out = []
    for item in reply.get("data", []):
        adsets = (item.get("adsets") or {}).get("data", [])
        ads = [ad for s in adsets for ad in (s.get("ads") or {}).get("data", [])]
        stats = ((item.get("insights") or {}).get("data") or [{}])[0]
        boost = boosts.get(item["id"])
        if boost and boost["status"] == "needs_ad" and ads:
            _update(db, "ad_boosts", boost["id"], status="ready", ad_id=str(ads[0]["id"]), error="")
        out.append({
            "id": item["id"], "name": item.get("name", ""), "status": item.get("status", ""),
            "effective_status": item.get("effective_status", ""), "created_time": item.get("created_time", ""),
            "needs_ad": not ads,
            "ads": [{"id": a["id"], "name": a.get("name", ""), "effective_status": a.get("effective_status", "")}
                    for a in ads],
            "adsets": [{"id": s["id"], "name": s.get("name", ""), "status": s.get("status", ""),
                        "effective_status": s.get("effective_status", ""),
                        "daily_inr": _number(s.get("daily_budget")) / PAISE,
                        "start_time": s.get("start_time", ""), "end_time": s.get("end_time", "")} for s in adsets],
            "spend_inr": _number(stats.get("spend")), "impressions": int(_number(stats.get("impressions"))),
            "reach": int(_number(stats.get("reach"))), "link_clicks": int(_number(stats.get("inline_link_clicks"))),
            "from_library": bool(boost), "audience": (boost or {}).get("audience", ""),
            "post_id": (boost or {}).get("post_id"), "phase": campaign_phase(item.get("status", ""), adsets),
        })
    return out


def set_campaign_active(campaign_id: str, active: bool) -> dict:
    """Switch a campaign and its ad sets on, or pause the campaign. Switching on needs an ad in it."""
    _own(campaign_id)
    if not active:
        graph("POST", campaign_id, {"status": "PAUSED"})
        return {"id": campaign_id, "status": "PAUSED"}
    detail = graph("GET", campaign_id, {"fields": "adsets.limit(10){id,ads.limit(1){id}}"})
    adsets = (detail.get("adsets") or {}).get("data", [])
    if not any((s.get("ads") or {}).get("data") for s in adsets):
        raise PublishError("This campaign has no ad yet, so it cannot run. Attach the ad in Ads Manager first.")
    graph("POST", campaign_id, {"status": "ACTIVE"})
    for adset in adsets:
        graph("POST", adset["id"], {"status": "ACTIVE"})
    return {"id": campaign_id, "status": "ACTIVE"}


def update_adset(adset_id: str, *, daily_inr: int | None = None, end_in_days: int | None = None,
                 start_at: str | None = None, db: WMVDB | None = None) -> dict:
    """Change an ad set's daily budget, make it end N days from now, or move its start (the length is kept)."""
    _own(adset_id)
    changes: dict[str, str] = {}
    start = parse_start(start_at)
    if start is not None:
        if end_in_days is not None:
            raise PublishError("Change the start or the end, not both at once.")
        current = graph("GET", adset_id, {"fields": "start_time,end_time"})
        was_start, was_end = _meta_time(current.get("start_time", "")), _meta_time(current.get("end_time", ""))
        if was_start is None or was_end is None:
            raise PublishError("This ad set has no end date, so its start cannot be moved here.")
        changes["start_time"] = _iso(start)
        changes["end_time"] = _iso(start + (was_end - was_start))
    if daily_inr is not None:
        check_budget(daily_inr, 1)
        changes["daily_budget"] = str(daily_inr * PAISE)
    if end_in_days is not None:
        check_budget(config.WMV_BOOST_MIN_DAILY_INR, end_in_days)
        changes["end_time"] = _iso(datetime.now(timezone.utc) + timedelta(days=end_in_days))
    if not changes:
        raise PublishError("Nothing to change.")
    graph("POST", adset_id, changes)
    if db is not None and "start_time" in changes:
        ensure_schema(db)
        db.conn.execute("UPDATE ad_boosts SET start_at=?, end_at=?, updated_at=? WHERE adset_id=?",
                        (changes["start_time"], changes["end_time"], _now(), adset_id))
        db.conn.commit()
    return {"id": adset_id, **changes}
