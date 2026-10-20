"""/wmv idea discovery: the idea deck and gap grid pages plus their API (P4).

Included from routes.py with one line, so the copier/writer routes merge cleanly.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from . import auth, config, ideas
from .db import NODE_STATUSES, WMVDB
from .routes import _secure, get_db

router = APIRouter(tags=["wmv-ideas"])


def _page(request: Request, name: str) -> Response:
    if not auth.valid_session(request.cookies.get(auth.SESSION_COOKIE)):
        return RedirectResponse("/wmv/login", status_code=303)
    return _secure(HTMLResponse((config.STATIC_DIR / name).read_text()))


@router.get("/ideas", response_class=HTMLResponse)
def ideas_page(request: Request) -> Response:
    return _page(request, "ideas.html")


@router.get("/gaps", response_class=HTMLResponse)
def gaps_page(request: Request) -> Response:
    return _page(request, "gaps.html")


api = APIRouter(prefix="/api", dependencies=[Depends(auth.require_auth)])


class DiscoverBody(BaseModel):
    n: int = Field(10, ge=1, le=ideas.MAX_IDEAS)
    angle_id: int | None = None
    persona_id: int | None = None
    emotion: str | int | None = None
    format_id: int | None = None
    structure_id: int | None = None
    live_hook_id: int | None = None
    focus_id: int | None = None
    mode: Literal["gap", "transfer"] = "gap"
    seed: int | None = None


class FeedbackBody(BaseModel):
    action: Literal["save", "reject", "saved", "rejected"]
    reason_tag: str = ""
    note: str | None = Field(None, max_length=1000)


@api.post("/ideas/discover")
def api_discover(body: DiscoverBody, db: WMVDB = Depends(get_db)) -> dict:
    try:
        filters = ideas.Filters(angle_id=body.angle_id, persona_id=body.persona_id,
                                emotion_id=ideas.resolve_emotion(db, body.emotion), format_id=body.format_id,
                                structure_id=body.structure_id, live_hook_id=body.live_hook_id,
                                focus_id=body.focus_id)
        client = ideas.make_client()
        return ideas.discover(db, body.n, filters, body.mode, client=client, seed=body.seed)
    except ideas.DiscoveryError as e:
        raise HTTPException(400, str(e)) from e
    except ideas.BudgetExceeded as e:
        raise HTTPException(429, str(e)) from e
    except ValueError as e:  # e.g. GOOGLE_AI_STUDIO_KEY not set
        raise HTTPException(503, f"LLM provider unavailable: {e}. Set the key or run with WMV_MOCK_PROVIDERS=1.") from e


@api.get("/ideas")
def api_ideas(status: str | None = Query(None), limit: int = Query(200, ge=1, le=1000),
              db: WMVDB = Depends(get_db)) -> list[dict]:
    if status and status != "all" and status not in NODE_STATUSES:
        raise HTTPException(400, f"status must be 'all' or one of {list(NODE_STATUSES)}")
    return ideas.list_ideas(db, status, limit)


@api.post("/ideas/{idea_id}/feedback")
def api_idea_feedback(idea_id: int, body: FeedbackBody, db: WMVDB = Depends(get_db)) -> dict:
    try:
        return ideas.record_feedback(db, idea_id, body.action, body.reason_tag, body.note)
    except ideas.DiscoveryError as e:
        raise HTTPException(404 if "not found" in str(e) else 400, str(e)) from e


@api.get("/gapgrid")
def api_gapgrid(db: WMVDB = Depends(get_db)) -> dict:
    return ideas.gap_grid(db)


@api.get("/weights")
def api_weights(limit: int = Query(200, ge=2, le=2000), db: WMVDB = Depends(get_db)) -> dict:
    return ideas.weights_debug(db, limit)


@api.get("/ideas/options")
def api_idea_options(db: WMVDB = Depends(get_db)) -> dict:
    """Filter choices for the deck: active angles/personas/formats, canonical emotions, structures, live hooks."""
    ideas.seed_formats(db)
    ideas.seed_live_hooks(db)
    snap = ideas.Snapshot.load(db)
    pools = ideas.slot_pools(snap)
    return {slot: [{"id": i, "title": snap.title(i)} for i in ids] for slot, ids in pools.items()} | {
        "reason_tags": list(ideas.REASON_TAGS)}


router.include_router(api)
