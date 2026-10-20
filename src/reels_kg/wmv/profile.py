"""Creator profile ingest: port of Kashify lib/instagram/{providers/apify.ts,parse-profile-url.ts,normalize.ts}.

httpx against the Apify REST API (no apify-client): profile actor (call + wait), posts actor
(start run, wait up to APIFY_RUN_TIMEOUT_SECONDS, abort on timeout and keep partial results),
dataset items, normalize. Then rank reels by views / median views, flag viral ones, keep the
top N and queue a blueprint job for each.
"""
from __future__ import annotations

import json
import re
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Protocol
from urllib.parse import urlparse

import httpx

from . import config, store
from .db import WMVDB

RETRY_DELAYS_SECONDS = [2.0, 6.0, 15.0]
USERNAME_RE = re.compile(r"^[a-z0-9._]{1,30}$")
RESERVED_PATHS = {"p", "reel", "reels", "tv", "stories", "explore", "accounts", "direct", "about", "developer",
                  "legal", "privacy", "help", "s"}
TRAILING_SEGMENTS = {"reels", "tagged", "saved", "channel", "guides", "followers", "following"}


class ProviderError(RuntimeError):
    def __init__(self, code: str, message: str = "", retryable: bool = False):
        super().__init__(message or code)
        self.code = code
        self.retryable = retryable


# ── parse-profile-url.ts ──

def parse_profile_input(raw_input: str) -> tuple[bool, str]:
    """(True, username) or (False, reason) with reason in empty|post_url|invalid_username|not_instagram|invalid_url."""
    raw = (raw_input or "").strip()
    if not raw:
        return False, "empty"
    if "/" not in raw and ".com" not in raw and ".am" not in raw:
        handle = raw.lstrip("@").lower()
        return (True, handle) if USERNAME_RE.match(handle) else (False, "invalid_username")
    url = raw if re.match(r"^https?://", raw, re.I) else f"https://{raw}"
    try:
        parsed = urlparse(url)
    except ValueError:
        return False, "invalid_url"
    host = (parsed.hostname or "").lower()
    host = re.sub(r"^(www\.|m\.)", "", host)
    if host not in ("instagram.com", "instagr.am"):
        return False, "not_instagram"
    segments = [s.lower() for s in parsed.path.split("/") if s]
    if not segments:
        return False, "invalid_username"
    first = segments[0]
    if first in ("p", "reel", "reels", "tv", "stories"):
        if first == "reels" and len(segments) == 1:
            return False, "invalid_username"
        return False, "post_url"
    if first in RESERVED_PATHS:
        return False, "invalid_username"
    rest = [s for s in segments[1:] if s not in TRAILING_SEGMENTS]
    if rest:
        return (False, "post_url") if rest[0] in ("p", "reel") else (False, "invalid_url")
    handle = first.lstrip("@")
    return (True, handle) if USERNAME_RE.match(handle) else (False, "invalid_username")


def instagram_profile_url(username: str) -> str:
    return f"https://www.instagram.com/{username}/"


# ── normalize.ts ──

@dataclass
class NormalizedMedia:
    shortcode: str
    permalink: str
    media_type: str
    caption: str | None
    hashtags: list[str]
    posted_at: str | None
    video_duration_seconds: float | None
    views: int | None
    likes: int | None
    comments: int | None
    thumbnail_url: str | None
    owner: str | None


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return max(0, round(value))
    if isinstance(value, str) and value.strip():
        try:
            return max(0, round(float(value)))
        except ValueError:
            return None
    return None


def map_media_type(kind: str | None, product_type: str | None = None) -> str | None:
    t, p = (kind or "").lower(), (product_type or "").lower()
    if t in ("sidecar", "carousel"):
        return "carousel"
    if t in ("image", "photo"):
        return "image"
    if t in ("video", "reel"):
        return "reel" if p in ("clips", "reels") or t == "reel" else "video"
    return None


def pick_views(item: dict) -> int | None:
    plays = _to_int(item.get("videoPlayCount"))
    return plays if plays is not None else _to_int(item.get("videoViewCount"))


def _iso(item: dict) -> str | None:
    ts = item.get("timestamp")
    if isinstance(ts, str):
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
        except ValueError:
            pass
    if isinstance(item.get("takenAtTimestamp"), (int, float)):
        return datetime.fromtimestamp(item["takenAtTimestamp"], tz=timezone.utc).isoformat()
    return None


def normalize_apify_post(raw: dict) -> NormalizedMedia | None:
    url = raw.get("url") if isinstance(raw.get("url"), str) else None
    shortcode = raw.get("shortCode") or raw.get("shortcode")
    if not shortcode and url:
        m = re.search(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", url)
        shortcode = m.group(1) if m else None
    media_type = map_media_type(raw.get("type"), raw.get("productType"))
    if not shortcode or not media_type:
        return None
    caption = raw.get("caption") if isinstance(raw.get("caption"), str) else None
    permalink = url if url and re.match(r"^https?://", url) else \
        f"https://www.instagram.com/{'p' if media_type in ('image', 'carousel') else 'reel'}/{shortcode}/"
    tags = {t.lstrip("#").lower() for t in (raw.get("hashtags") or []) if isinstance(t, str) and t}
    tags |= {m.lower() for m in re.findall(r"#([\w]+)", caption or "")}
    duration = raw.get("videoDuration")
    return NormalizedMedia(
        shortcode=shortcode, permalink=permalink, media_type=media_type, caption=caption, hashtags=sorted(tags)[:60],
        posted_at=_iso(raw), video_duration_seconds=round(duration, 2) if isinstance(duration, (int, float)) else None,
        views=pick_views(raw), likes=_to_int(raw.get("likesCount")), comments=_to_int(raw.get("commentsCount")),
        thumbnail_url=raw.get("displayUrl") or ((raw.get("images") or [None])[0]), owner=raw.get("ownerUsername"))


# ── apify.ts ──

@dataclass
class RunHandle:
    run_id: str
    dataset_id: str | None
    status: str
    item_count: int = 0


def _map_status(status: str | None) -> str:
    if status in ("READY", "RUNNING", "SUCCEEDED", "FAILED", "TIMED-OUT", "TIMED_OUT", "ABORTED", "ABORTING"):
        return status.replace("-", "_")
    return "RUNNING"


class InstagramProvider(Protocol):
    def fetch_profile(self, username: str) -> tuple[dict, int]: ...
    def start_posts_run(self, username: str, max_items: int) -> RunHandle: ...
    def get_run(self, run_id: str, wait_seconds: int = 0) -> RunHandle: ...
    def abort_run(self, run_id: str) -> None: ...
    def list_run_items(self, dataset_id: str, offset: int, limit: int) -> tuple[list[NormalizedMedia], int]: ...


class ApifyProvider:
    name = "apify"

    def __init__(self, token: str | None = None, client: httpx.Client | None = None,
                 retry_delays: list[float] | None = None, sleep: Callable[[float], None] = time.sleep):
        self.token = token if token is not None else config.APIFY_TOKEN
        if not self.token:
            raise ProviderError("not_configured", "APIFY_TOKEN is not set (or use WMV_MOCK_PROVIDERS=1)")
        self.http = client or httpx.Client(base_url=config.APIFY_BASE_URL, timeout=90.0)
        self.retry_delays = RETRY_DELAYS_SECONDS if retry_delays is None else retry_delays
        self.sleep = sleep
        self.posts_actor = config.APIFY_INSTAGRAM_POSTS_ACTOR.replace("/", "~")
        self.profile_actor = config.APIFY_INSTAGRAM_PROFILE_ACTOR.replace("/", "~")

    def _request(self, label: str, method: str, path: str, **kwargs: Any) -> Any:
        headers = {"Authorization": f"Bearer {self.token}"}  # header, never the query string (keeps it out of logs)
        last: Exception | None = None
        status: int | None = None
        for attempt in range(len(self.retry_delays) + 1):
            try:
                res = self.http.request(method, path, headers=headers, **kwargs)
                status = res.status_code
                if status == 429 or status >= 500:
                    raise httpx.HTTPStatusError(f"HTTP {status}", request=res.request, response=res)
                if status >= 400:
                    raise ProviderError("provider_error", f"{label}: HTTP {status}", False)
                return res.json()
            except ProviderError:
                raise
            except (httpx.HTTPError, ValueError) as e:
                last = e
                retryable = status is None or status == 429 or status >= 500
                if not retryable or attempt == len(self.retry_delays):
                    break
                self.sleep(self.retry_delays[attempt])
        if status == 429:
            raise ProviderError("rate_limited", f"{label}: {last}", True)
        raise ProviderError("provider_error", f"{label}: {last}", True)

    def _handle(self, data: dict) -> RunHandle:
        run = data.get("data", data)
        stats = run.get("stats") or {}
        return RunHandle(run_id=run.get("id", ""), dataset_id=run.get("defaultDatasetId"),
                         status=_map_status(run.get("status")), item_count=int(stats.get("itemCount") or 0))

    def fetch_profile(self, username: str) -> tuple[dict, int]:
        run = self._handle(self._request("profile.call", "POST", f"/acts/{self.profile_actor}/runs",
                                         params={"waitForFinish": 60}, json={"usernames": [username]}))
        if run.status != "SUCCEEDED":
            raise ProviderError("provider_error", f"profile run {run.status}", run.status == "TIMED_OUT")
        items = self._request("profile.items", "GET", f"/datasets/{run.dataset_id}/items",
                              params={"limit": 5, "clean": "true"})
        items = items if isinstance(items, list) else []
        if not items:
            raise ProviderError("account_not_found", "no profile returned")
        item = items[0]
        if item.get("error"):
            code = str(item["error"]).lower()
            desc = f"{code} {item.get('errorDescription', '')}".lower()
            if code == "not_found" or any(s in desc for s in ("not found", "does not exist", "404", "no user")):
                raise ProviderError("account_not_found", item.get("errorDescription") or item["error"])
            if code in ("private", "restricted") or "private" in desc:
                raise ProviderError("account_private", item.get("errorDescription") or item["error"])
            raise ProviderError("provider_error", item.get("errorDescription") or item["error"], True)
        if item.get("private") or item.get("isPrivate"):
            raise ProviderError("account_private", "account is private")
        return {"username": item.get("username") or username, "full_name": item.get("fullName"),
                "followers": _to_int(item.get("followersCount")), "posts": _to_int(item.get("postsCount"))}, len(items)

    def start_posts_run(self, username: str, max_items: int) -> RunHandle:
        return self._handle(self._request("posts.start", "POST", f"/acts/{self.posts_actor}/runs", json={
            "directUrls": [instagram_profile_url(username)], "resultsType": "posts", "resultsLimit": max_items,
            "addParentData": False}))

    def get_run(self, run_id: str, wait_seconds: int = 0) -> RunHandle:
        return self._handle(self._request("run.get", "GET", f"/actor-runs/{run_id}",
                                          params={"waitForFinish": max(0, min(wait_seconds, 60))}))

    def abort_run(self, run_id: str) -> None:
        try:
            self._request("run.abort", "POST", f"/actor-runs/{run_id}/abort")
        except ProviderError:
            pass  # best-effort

    def list_run_items(self, dataset_id: str, offset: int, limit: int) -> tuple[list[NormalizedMedia], int]:
        items = self._request("dataset.items", "GET", f"/datasets/{dataset_id}/items",
                              params={"offset": offset, "limit": limit, "clean": "true"})
        items = items if isinstance(items, list) else []
        return [m for m in (normalize_apify_post(i) for i in items if isinstance(i, dict)) if m], len(items)


def get_provider() -> InstagramProvider:
    if config.WMV_MOCK_PROVIDERS:
        from .mock_providers import MockInstagramProvider

        return MockInstagramProvider()
    return ApifyProvider()


def wait_for_run(provider: InstagramProvider, run: RunHandle, timeout_s: int,
                 clock: Callable[[], float] = time.monotonic) -> RunHandle:
    deadline = clock() + timeout_s
    while run.status in ("READY", "RUNNING"):
        remaining = deadline - clock()
        if remaining <= 0:
            provider.abort_run(run.run_id)  # keep the partial dataset
            return provider.get_run(run.run_id, 0)
        run = provider.get_run(run.run_id, int(min(60, max(1, remaining))))
    return run


# ── Ranking + ingest ──

@dataclass
class RankedMedia:
    media: NormalizedMedia
    ratio: float
    viral: bool


def rank_by_median(media: list[NormalizedMedia], top_n: int, viral_ratio: float | None = None) -> list[RankedMedia]:
    """Videos only; ratio = views / median(views). Top N by ratio (ties: views, then newest)."""
    threshold = config.WMV_VIRAL_RATIO if viral_ratio is None else viral_ratio
    videos = [m for m in media if m.media_type in ("reel", "video") and m.views is not None]
    if not videos:
        return []
    median = statistics.median(m.views for m in videos) or 1  # type: ignore[misc]
    ranked = [RankedMedia(m, round((m.views or 0) / median, 3), (m.views or 0) / median >= threshold) for m in videos]
    ranked.sort(key=lambda r: (r.ratio, r.media.views or 0, r.media.posted_at or ""), reverse=True)
    return ranked[:max(0, top_n)]


@dataclass
class ProfileOutcome:
    username: str
    pulled: int
    kept: list[dict] = field(default_factory=list)
    cost_usd: float = 0.0


def run_profile(db: WMVDB, handle: str, limit: int | None = None, provider: InstagramProvider | None = None,
                enqueue: Callable[[int, str], int | None] | None = None,
                progress: Callable[[str], None] = lambda _s: None) -> ProfileOutcome:
    store.ensure_schema(db)
    ok, value = parse_profile_input(handle)
    if not ok:
        raise ProviderError(value, f"Not an Instagram profile handle or URL ({value}): {handle}")
    username, top_n = value, limit or config.WMV_PROFILE_TOP_N
    provider = provider or get_provider()
    progress("profile")
    profile, profile_results = provider.fetch_profile(username)
    cost = profile_results * config.APIFY_PROFILE_UNIT_COST_USD
    progress("posts")
    pull = max(config.WMV_PROFILE_PULL_ITEMS, top_n)
    run = wait_for_run(provider, provider.start_posts_run(username, pull), config.APIFY_RUN_TIMEOUT_SECONDS)
    media: list[NormalizedMedia] = []
    raw_count = 0
    if run.dataset_id:
        offset = 0
        while offset < pull:
            items, n = provider.list_run_items(run.dataset_id, offset, min(100, pull - offset))
            media += items
            raw_count += n
            if n == 0:
                break
            offset += n
    cost += raw_count * config.APIFY_POSTS_UNIT_COST_USD
    progress("rank")
    outcome = ProfileOutcome(username=username, pulled=raw_count, cost_usd=cost)
    for rank, r in enumerate(rank_by_median(media, top_n), 1):
        m = r.media
        ref_id = store.upsert_ref(
            db, m.permalink, "instagram", creator=m.owner or username, views=m.views, likes=m.likes,
            viral_flag=r.viral, meta={"shortcode": m.shortcode, "caption": m.caption, "views_ratio": r.ratio,
                                      "rank": rank, "source": f"profile:@{username}", "posted_at": m.posted_at,
                                      "creator_name": profile.get("full_name"), "thumbnail_url": m.thumbnail_url})
        current = store.get_ref(db, ref_id) or {}
        job_id = enqueue(ref_id, m.permalink) if enqueue and current.get("status") != "blueprinted" else None
        outcome.kept.append({"ref_id": ref_id, "url": m.permalink, "views": m.views, "ratio": r.ratio,
                             "viral": r.viral, "job_id": job_id})
    return outcome


def outcome_json(outcome: ProfileOutcome) -> dict:
    return json.loads(json.dumps(outcome.__dict__, default=str))
