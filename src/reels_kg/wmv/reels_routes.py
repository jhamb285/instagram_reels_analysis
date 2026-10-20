"""/wmv saved reels: the Reels page, its API and the reel thumbnail route.

A separate router (mounted next to the others in web/app.py). The page needs auth.is_authenticated;
/wmv/api/* takes a session or the Kronus bearer token. "Copy for WMV" reuses POST /wmv/api/ingest/reel.
"""
from __future__ import annotations

from typing import Iterator, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from . import auth, config, reels
from .db import WMVDB
from .routes import _secure

router = APIRouter(prefix="/wmv", tags=["wmv-reels"])


def get_reels_db() -> Iterator[WMVDB]:
    db = WMVDB(config.WMV_DB_PATH)
    try:
        reels.ensure_schema(db)
        yield db
    finally:
        db.close()


@router.get("/reels", response_class=HTMLResponse)
def reels_page(request: Request) -> Response:
    if not auth.is_authenticated(request):
        return RedirectResponse("/wmv/login", status_code=303)
    return _secure(HTMLResponse((config.STATIC_DIR / "reels.html").read_text(encoding="utf-8")))


@router.get("/media/reel-thumbs/{name}", include_in_schema=False)
def reel_thumb(name: str, request: Request) -> Response:
    if not auth.is_authenticated(request):
        raise HTTPException(401, "Login required")
    path = reels.thumb_path(name)
    if path is None:
        raise HTTPException(404, "Not found")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


api = APIRouter(prefix="/api", dependencies=[Depends(auth.require_auth)])


@api.get("/reels")
def list_reels(q: str = Query("", max_length=200), category: str = Query("", max_length=60),
               post_type: str = Query("", max_length=30), sort: Literal["newest", "rating"] = Query("newest"),
               db: WMVDB = Depends(get_reels_db)) -> dict:
    return reels.list_reels(db, q=q, category=category, post_type=post_type, sort=sort)


@api.get("/reels/{node_id}")
def get_reel(node_id: int, db: WMVDB = Depends(get_reels_db)) -> dict:
    reel = reels.reel_detail(db, node_id)
    if reel is None:
        raise HTTPException(404, f"Reel {node_id} not found")
    return reel


router.include_router(api)
