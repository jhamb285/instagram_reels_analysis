"""Viral finder: the page and /wmv/api/viral/* (watchlist, scan, finds, make an idea, dismiss, seed).

Mounted from content_routes. Page needs a session; the API takes a session or the Kronus bearer token.
"""
from __future__ import annotations

from typing import Iterator, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from . import auth, config, ideas_routes, jobs, store, viral, viral_scan, viral_seed, viral_store
from .db import WMVDB
from .routes import _secure

page = APIRouter(tags=["wmv-viral"])  # mounted under content_routes.router, which carries /wmv
api = APIRouter(prefix="/api/viral", tags=["wmv-viral"], dependencies=[Depends(auth.require_auth)])

Shortcode = Path(pattern=r"^[A-Za-z0-9_-]{1,40}$")


def get_viral_db() -> Iterator[WMVDB]:
    db = WMVDB(config.WMV_DB_PATH)
    try:
        store.ensure_schema(db)
        yield db
    finally:
        db.close()


@page.get("/viral", response_class=HTMLResponse)
def viral_page(request: Request) -> Response:
    if not auth.is_authenticated(request):
        return RedirectResponse("/wmv/login", status_code=303)
    return _secure(HTMLResponse((config.STATIC_DIR / "viral.html").read_text(encoding="utf-8")))


class WatchIn(BaseModel):
    handles: list[str] = Field(min_length=1, max_length=50)
    note: str = Field("", max_length=200)


class ScanIn(BaseModel):
    handles: list[str] | None = Field(None, max_length=100)
    per_creator: int = Field(viral_scan.DEFAULT_PER_CREATOR, ge=1, le=viral_scan.MAX_PER_CREATOR)
    min_score: float = Field(viral.DEFAULT_MIN_SCORE, ge=1.0, le=100.0)


class IdeaIn(BaseModel):
    content_type: Literal["either", "reel", "carousel"] = "either"
    city: Literal["dubai", "bangalore"] = "dubai"


def _normalize_all(raw: list[str]) -> list[str]:
    handles, bad = [], []
    for item in raw:
        try:
            handles.append(viral.normalize_handle(item))
        except viral.HandleError as e:
            bad.append(str(e))
    if bad:
        raise HTTPException(400, "; ".join(bad))
    return list(dict.fromkeys(handles))


def _costs() -> dict:
    return {"cost_per_post_usd": config.APIFY_POSTS_UNIT_COST_USD, "profile_cost_usd": config.APIFY_PROFILE_UNIT_COST_USD,
            "max_handles_per_scan": viral_scan.MAX_HANDLES, "default_per_creator": viral_scan.DEFAULT_PER_CREATOR,
            "max_per_creator": viral_scan.MAX_PER_CREATOR, "default_min_score": viral.DEFAULT_MIN_SCORE}


@api.get("/watchlist")
def get_watchlist(db: WMVDB = Depends(get_viral_db)) -> dict:
    return {"items": viral_store.list_watchlist(db), **_costs()}


@api.post("/watchlist", status_code=201)
def add_watchlist(body: WatchIn, db: WMVDB = Depends(get_viral_db)) -> dict:
    added, existing = viral_store.add_handles(db, _normalize_all(body.handles), body.note.strip())
    return {"added": added, "existing": existing, "items": viral_store.list_watchlist(db)}


@api.delete("/watchlist/{handle}")
def remove_watchlist(handle: str, db: WMVDB = Depends(get_viral_db)) -> dict:
    try:
        name = viral.normalize_handle(handle)
    except viral.HandleError as e:
        raise HTTPException(400, str(e)) from e
    if not viral_store.remove_handle(db, name):
        raise HTTPException(404, f"@{name} is not on the watchlist")
    return {"removed": name}


@api.get("/seed")
def seed(limit: int = Query(15, ge=1, le=100), db: WMVDB = Depends(get_viral_db)) -> dict:
    """Dry run: creators of saved reels that are not on the watchlist yet. Add them with POST /watchlist."""
    return {"items": viral_seed.propose_handles(db, limit)}


def _scan_handles(body: ScanIn, db: WMVDB) -> tuple[list[str], int]:
    """(handles to scan, handles skipped by the cap). Explicit lists over the cap are refused."""
    if body.handles is not None:
        handles = _normalize_all(body.handles)
        if len(handles) > viral_scan.MAX_HANDLES:
            raise HTTPException(400, f"At most {viral_scan.MAX_HANDLES} creators per scan; got {len(handles)}")
        return handles, 0
    handles = viral_store.scan_order(db)
    return handles[:viral_scan.MAX_HANDLES], max(0, len(handles) - viral_scan.MAX_HANDLES)


@api.post("/scan", status_code=202)
def start_scan(body: ScanIn, db: WMVDB = Depends(get_viral_db)) -> dict:
    handles, skipped = _scan_handles(body, db)
    if not handles:
        raise HTTPException(400, "Nothing to scan: add creators to the watchlist or pass handles")
    try:
        job_id = jobs.enqueue(db, "viral_scan", {"handles": handles, "per_creator": body.per_creator,
                                                 "min_score": body.min_score})
    except jobs.CapReached as e:
        raise HTTPException(429, str(e)) from e
    return {"job_id": job_id, "handles": handles, "skipped": skipped,
            "estimated_cost_usd": viral_scan.estimate_cost_usd(len(handles), body.per_creator)}


@api.get("")
def list_finds(status: Literal["new", "idea", "dismissed", "all"] = Query("new"),
               min_score: float | None = Query(None, ge=0), handle: str | None = Query(None, max_length=200),
               db: WMVDB = Depends(get_viral_db)) -> dict:
    name = _normalize_all([handle])[0] if handle else None
    items = viral_store.list_finds(db, status, min_score, name)
    return {"items": items, "count": len(items)}


def _find_or_404(db: WMVDB, shortcode: str) -> dict:
    find = viral_store.get_find(db, shortcode)
    if find is None:
        raise HTTPException(404, f"Find {shortcode} not found")
    return find


@api.post("/{shortcode}/idea", status_code=202)
def make_idea(request: Request, body: IdeaIn | None = None, shortcode: str = Shortcode,
              db: WMVDB = Depends(get_viral_db)) -> dict:
    """Same path as POST /ideas/from-reel for this reel's link; the find becomes `idea` once the job is queued."""
    find = _find_or_404(db, shortcode)
    opts = body or IdeaIn()
    queued = ideas_routes.api_idea_from_reel(
        ideas_routes.FromReelIn(url=find["url"], content_type=opts.content_type, city=opts.city), request, db)
    viral_store.set_status(db, shortcode, "idea", idea_job_id=queued.get("job_id"))
    return {**queued, "shortcode": shortcode, "status": "idea"}


@api.post("/{shortcode}/dismiss")
def dismiss(shortcode: str = Shortcode, db: WMVDB = Depends(get_viral_db)) -> dict:
    _find_or_404(db, shortcode)
    viral_store.set_status(db, shortcode, "dismissed")
    return {"shortcode": shortcode, "status": "dismissed"}
