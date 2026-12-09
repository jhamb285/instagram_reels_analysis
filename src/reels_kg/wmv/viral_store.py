"""SQLite access for the viral finder: watchlist and finds. Tables are created by store.ensure_schema."""
from __future__ import annotations

from typing import Any

from . import store
from .db import WMVDB
from .viral import ScoredReel, engagement_rate

STATUSES = ("new", "idea", "dismissed")
_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"


# ── watchlist ──

def list_watchlist(db: WMVDB) -> list[dict]:
    rows = db.conn.execute("SELECT w.*, (SELECT COUNT(*) FROM viral_finds f WHERE f.handle=w.handle AND f.status='new') "
                           "AS new_finds FROM viral_watchlist w ORDER BY w.handle").fetchall()
    return [dict(r) for r in rows]


def add_handles(db: WMVDB, handles: list[str], note: str = "") -> tuple[list[str], list[str]]:
    """Insert handles; returns (added, already_there)."""
    added, existing = [], []
    for handle in dict.fromkeys(handles):
        cur = db.conn.execute("INSERT OR IGNORE INTO viral_watchlist(handle, note) VALUES(?, ?)", (handle, note))
        (added if cur.rowcount else existing).append(handle)
    db.conn.commit()
    return added, existing


def remove_handle(db: WMVDB, handle: str) -> bool:
    cur = db.conn.execute("DELETE FROM viral_watchlist WHERE handle=?", (handle,))
    db.conn.commit()
    return cur.rowcount > 0


def scan_order(db: WMVDB) -> list[str]:
    """Watchlist handles, never-scanned first, then least recently scanned."""
    rows = db.conn.execute("SELECT handle FROM viral_watchlist "
                           "ORDER BY last_scanned_at IS NOT NULL, last_scanned_at, handle").fetchall()
    return [r["handle"] for r in rows]


def mark_scanned(db: WMVDB, handle: str, median_views: float | None, followers: int | None) -> None:
    db.conn.execute("INSERT OR IGNORE INTO viral_watchlist(handle) VALUES(?)", (handle,))
    db.conn.execute(f"UPDATE viral_watchlist SET last_scanned_at={_NOW}, median_views=?, "
                    "followers=COALESCE(?, followers) WHERE handle=?", (median_views, followers, handle))
    db.conn.commit()


# ── finds ──

def find_exists(db: WMVDB, shortcode: str) -> bool:
    return db.conn.execute("SELECT 1 FROM viral_finds WHERE shortcode=?", (shortcode,)).fetchone() is not None


def upsert_find(db: WMVDB, handle: str, reel: ScoredReel, median_views: float, sample: int) -> bool:
    """Insert a find, or refresh the numbers of an existing one (status, idea and found_at are left alone).
    Returns True when the find is new."""
    is_new = not find_exists(db, reel.shortcode)
    db.conn.execute(
        "INSERT INTO viral_finds(shortcode, handle, url, caption, hook, views, likes, comments, posted_at, duration, "
        "median_views, sample, score, thumbnail_url) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(shortcode) DO UPDATE SET views=excluded.views, likes=excluded.likes, comments=excluded.comments, "
        "median_views=excluded.median_views, sample=excluded.sample, score=excluded.score, "
        "thumbnail_url=COALESCE(excluded.thumbnail_url, thumbnail_url), caption=excluded.caption, hook=excluded.hook",
        (reel.shortcode, handle, reel.url, reel.caption, reel.hook, reel.views, reel.likes, reel.comments,
         reel.posted_at, reel.duration, median_views, sample, reel.score, reel.thumbnail_url))
    db.conn.commit()
    return is_new


def _public(row: Any) -> dict:
    out = dict(row)
    out["engagement"] = engagement_rate(out["likes"], out["comments"], out["views"])
    return out


def get_find(db: WMVDB, shortcode: str) -> dict | None:
    row = db.conn.execute("SELECT * FROM viral_finds WHERE shortcode=?", (shortcode,)).fetchone()
    return _public(row) if row else None


def list_finds(db: WMVDB, status: str = "new", min_score: float | None = None, handle: str | None = None,
               limit: int = 300) -> list[dict]:
    where, args = [], []  # type: list[str], list[Any]
    if status != "all":
        where.append("status=?")
        args.append(status)
    if min_score is not None:
        where.append("score>=?")
        args.append(min_score)
    if handle:
        where.append("handle=?")
        args.append(handle)
    sql = "SELECT * FROM viral_finds" + (f" WHERE {' AND '.join(where)}" if where else "")
    rows = db.conn.execute(f"{sql} ORDER BY score DESC, views DESC LIMIT ?", (*args, limit)).fetchall()
    return [resolve_idea(db, _public(r)) for r in rows]


def set_status(db: WMVDB, shortcode: str, status: str, idea_job_id: int | None = None) -> None:
    db.conn.execute("UPDATE viral_finds SET status=?, idea_job_id=COALESCE(?, idea_job_id) WHERE shortcode=?",
                    (status, idea_job_id, shortcode))
    db.conn.commit()


def resolve_idea(db: WMVDB, find: dict) -> dict:
    """Fill idea_id from the idea job (following result.next_job_id from the blueprint job) once it has finished."""
    find["idea_job_status"] = None
    job_id = find.get("idea_job_id")
    if find["status"] != "idea" or not job_id:
        return find
    if find.get("idea_id"):
        return find
    for _ in range(3):
        job = store.get_job(db, int(job_id))
        if job is None:
            break
        find["idea_job_status"] = job["status"]
        result = job.get("result") or {}
        if job["status"] == "done" and result.get("idea_id"):
            db.conn.execute("UPDATE viral_finds SET idea_id=? WHERE shortcode=?", (int(result["idea_id"]), find["shortcode"]))
            db.conn.commit()
            find["idea_id"] = int(result["idea_id"])
            break
        if job["status"] == "done" and result.get("next_job_id"):
            job_id = result["next_job_id"]
            continue
        break
    return find
