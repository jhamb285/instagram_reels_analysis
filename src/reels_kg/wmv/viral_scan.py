"""The `viral_scan` job: pull each watchlist creator's recent posts, score them, keep the outliers.

One handle failing (private, not found, provider error) never fails the others: each gets a result line.
"""
from __future__ import annotations

from typing import Callable

from . import config, profile, viral, viral_store
from .db import WMVDB

MAX_HANDLES = 20
DEFAULT_PER_CREATOR = 30
MAX_PER_CREATOR = 60


def estimate_cost_usd(handles: int, per_creator: int) -> float:
    """Posts pulled x posts unit cost (the profile lookup per handle is extra, see profile_cost_usd)."""
    return round(handles * per_creator * config.APIFY_POSTS_UNIT_COST_USD, 4)


def _pull_posts(provider: profile.InstagramProvider, handle: str, limit: int) -> list[profile.NormalizedMedia]:
    run = profile.wait_for_run(provider, provider.start_posts_run(handle, limit), config.APIFY_RUN_TIMEOUT_SECONDS)
    media: list[profile.NormalizedMedia] = []
    if not run.dataset_id:
        return media
    offset = 0
    while offset < limit:
        items, n = provider.list_run_items(run.dataset_id, offset, min(100, limit - offset))
        media += items
        if n == 0:
            break
        offset += n
    return media


def _scan_one(db: WMVDB, provider: profile.InstagramProvider, handle: str, per_creator: int,
              min_score: float) -> dict:
    info, _ = provider.fetch_profile(handle)
    media = _pull_posts(provider, handle, per_creator)
    scores = viral.score_creator(media, min_score)
    viral_store.mark_scanned(db, handle, scores.median_views, info.get("followers"))
    new = 0
    for reel in scores.reels:
        if reel.outlier or viral_store.find_exists(db, reel.shortcode):
            new += viral_store.upsert_find(db, handle, reel, scores.median_views or 0.0, scores.sample)
    if scores.note:
        line, status = f"@{handle}: {scores.note}", "too_few"
    else:
        line = (f"@{handle}: {len(media)} posts, {scores.sample} reels, typical {round(scores.median_views or 0):,} views, "
                f"{len(scores.outliers)} at {min_score:g}x or more ({new} new)")
        status = "ok"
    return {"handle": handle, "status": status, "line": line, "pulled": len(media), "scored": scores.sample,
            "median_views": scores.median_views, "followers": info.get("followers"),
            "outliers": len(scores.outliers), "new_finds": new}


def run_viral_scan(db: WMVDB, payload: dict, progress: Callable[[str], None] = lambda _s: None,
                   provider: profile.InstagramProvider | None = None) -> tuple[dict, float]:
    handles = list(dict.fromkeys(payload.get("handles") or []))[:MAX_HANDLES]
    per_creator = max(1, min(int(payload.get("per_creator") or DEFAULT_PER_CREATOR), MAX_PER_CREATOR))
    min_score = float(payload.get("min_score") or viral.DEFAULT_MIN_SCORE)
    provider = provider or profile.get_provider()
    results: list[dict] = []
    for i, handle in enumerate(handles, 1):
        progress(f"@{handle} ({i}/{len(handles)})")
        try:
            results.append(_scan_one(db, provider, handle, per_creator, min_score))
        except Exception as e:  # noqa: BLE001 — one bad handle must not stop the scan
            code = getattr(e, "code", type(e).__name__)
            results.append({"handle": handle, "status": "error", "error": f"{code}: {e}", "pulled": 0,
                            "line": f"@{handle}: skipped, {code}: {e}", "new_finds": 0, "outliers": 0})
    pulled = sum(r["pulled"] for r in results)
    profile_cost = round(sum(1 for r in results if r["status"] != "error") * config.APIFY_PROFILE_UNIT_COST_USD, 4)
    estimated = round(pulled * config.APIFY_POSTS_UNIT_COST_USD, 4)
    result = {"handles": results, "lines": [r["line"] for r in results], "posts_pulled": pulled,
              "estimated_cost_usd": estimated, "profile_cost_usd": profile_cost,
              "new_finds": sum(r["new_finds"] for r in results), "failed": sum(r["status"] == "error" for r in results),
              "per_creator": per_creator, "min_score": min_score}
    return result, round(estimated + profile_cost, 4)
