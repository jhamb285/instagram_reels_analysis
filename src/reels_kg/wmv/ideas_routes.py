"""/wmv idea discovery: the idea deck and gap grid pages plus their API (P4).

Included from routes.py with one line, so the copier/writer routes merge cleanly.
"""
from __future__ import annotations

from typing import Iterator, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, model_validator

from . import auth, config, idea_jobs, idea_service, ideas, ideas_store, jobs, library, store
from .db import NODE_STATUSES, WMVDB
from .routes import _secure, get_db

router = APIRouter(tags=["wmv-ideas"])

# Flip to True when the rebuilt Ideas page ships: /wmv/gaps, /wmv/copy and /wmv/scripts then redirect (307) into it.
IDEAS_V2 = True

ContentType = Literal["reel", "carousel", "either"]
Stage = Literal["idea", "scripted", "storyboarded", "building", "made", "posted"]


def get_idea_db() -> Iterator[WMVDB]:
    """The content DB with the ideas/scripts/outputs schema ensured (store.ensure_schema)."""
    db = WMVDB(config.WMV_DB_PATH)
    try:
        store.ensure_schema(db)
        yield db
    finally:
        db.close()


def redirect_to_ideas(request: Request, query: str) -> Response | None:
    """The 307 into the new Ideas page when IDEAS_V2 is on (login first when there is no session); else None."""
    if not IDEAS_V2:
        return None
    if not auth.is_authenticated(request):
        return RedirectResponse("/wmv/login", status_code=303)
    return RedirectResponse(f"/wmv/ideas?{query}", status_code=307)


def _page(request: Request, name: str) -> Response:
    if not auth.is_authenticated(request):
        return RedirectResponse("/wmv/login", status_code=303)
    return _secure(HTMLResponse((config.STATIC_DIR / name).read_text()))


@router.get("/ideas", response_class=HTMLResponse)
def ideas_page(request: Request) -> Response:
    return _page(request, "ideas.html")


@router.get("/gaps", response_class=HTMLResponse)
def gaps_page(request: Request) -> Response:
    return redirect_to_ideas(request, "view=gaps") or _page(request, "gaps.html")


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
              view: Literal["v2"] | None = Query(None), q: str | None = Query(None, max_length=200),
              content_type: ContentType | None = Query(None), stage: Stage | None = Query(None),
              pillar: str | None = Query(None, max_length=80), emotion: str | None = Query(None, max_length=80),
              format: str | None = Query(None, max_length=80),  # noqa: A002
              storyline: str | None = Query(None, max_length=80), series: str | None = Query(None, max_length=80),
              origin: str | None = Query(None, max_length=20), city: str | None = Query(None, max_length=20),
              db: WMVDB = Depends(get_idea_db)) -> list[dict]:
    """Without `view=v2` or a new filter: the discover ideas exactly as before (status filter). With them: every
    feature idea in the ideas_store shape, with code, best_hook_score and counts."""
    new_filters = {"q": q, "content_type": content_type, "stage": stage, "pillar": pillar, "emotion": emotion,
                   "format": format, "storyline": storyline, "series": series, "origin": origin}
    if view != "v2" and not any(new_filters.values()) and not city:
        if status and status != "all" and status not in NODE_STATUSES:
            raise HTTPException(400, f"status must be 'all' or one of {list(NODE_STATUSES)}")
        return ideas.list_ideas(db, status, limit)
    return idea_service.list_v2(db, new_filters, city, limit)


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


# ── Ideas API v2 (idea page): create, read, edit, hooks, from a reel. Static paths come before /ideas/{idea_id}. ──

class HookIn(BaseModel):
    line: str = Field(min_length=1, max_length=400)
    type: str = Field("", max_length=60)
    sub: str = Field("", max_length=400)


class HookPatch(BaseModel):
    line: str | None = Field(None, min_length=1, max_length=400)
    type: str | None = Field(None, max_length=60)
    sub: str | None = Field(None, max_length=400)
    built: bool | None = None
    pick: bool | None = None
    visual: str | None = Field(None, max_length=400)
    format: str | None = Field(None, max_length=120)  # noqa: A003


class IdeaFields(BaseModel):
    pitch: str | None = Field(None, max_length=2000)
    content_type: ContentType | None = None
    pillar: str | None = Field(None, max_length=80)
    emotion: str | None = Field(None, max_length=80)
    format: str | None = Field(None, max_length=80)
    storyline: str | None = Field(None, max_length=80)
    series: str | None = Field(None, max_length=80)
    persona: str | None = Field(None, max_length=120)
    angle: str | None = Field(None, max_length=120)
    city_scope: str | None = Field(None, max_length=40)
    notes: str | None = Field(None, max_length=4000)


class IdeaCreate(IdeaFields):
    title: str = Field(min_length=1, max_length=200)
    hooks: list[HookIn | str] = Field(default_factory=list, max_length=20)


class IdeaPatch(IdeaFields):
    title: str | None = Field(None, min_length=1, max_length=200)
    stage: Stage | None = None


class FromReelIn(BaseModel):
    url: str | None = Field(None, min_length=8, max_length=500)
    reel_node_id: int | None = None
    ref_id: int | None = None
    content_type: ContentType = "either"
    city: Literal["dubai", "bangalore"] | None = None  # None: the source's own city when it names one of ours, else Dubai
    match: bool | None = None  # keep the source's format (None: yes for a post, no for a video)


class OutputIn(BaseModel):
    kind: Literal["video", "carousel"]
    file: str = Field("", max_length=200)  # video: the file in the library folder
    carousel: str = Field("", max_length=90)  # carousel: its id (folder under library/carousels)
    # videos: "", dubai or bangalore (checked in register_video); carousels: any city folder in the library
    city: str = Field("", max_length=31, pattern=r"^([a-z][a-z-]{0,30})?$")
    script_id: int | None = Field(None, ge=1)
    design: str = Field("", max_length=60)
    cut: Literal["full", "hook", "test", "study"] | None = None
    hook: str | None = Field(None, max_length=20)

    @model_validator(mode="after")
    def _video_city(self) -> "OutputIn":
        if self.kind == "video" and self.city not in library.VIDEO_CITIES:
            raise ValueError(f"city must be one of {list(library.VIDEO_CITIES)} for a video")
        return self


class SuggestIn(BaseModel):
    n: int = Field(5, ge=1, le=idea_jobs.MAX_NEW_HOOKS)


def _idea_errors(e: Exception) -> HTTPException:
    if isinstance(e, idea_service.IdeaNotFound):
        return HTTPException(404, str(e))
    if isinstance(e, idea_service.IdeaConflict):
        return HTTPException(409, str(e))
    return HTTPException(404 if "not found" in str(e) else 400, str(e))


_IDEA_ERRORS = (ideas_store.IdeaError, idea_service.IdeaNotFound, idea_service.IdeaConflict)


def _cleaned(body: BaseModel) -> dict:
    return {k: ("" if v is None else v) for k, v in body.model_dump(exclude_unset=True).items()}


@api.get("/ideas/facets")
def api_idea_facets(db: WMVDB = Depends(get_idea_db)) -> dict:
    """Distinct values with counts for the filter dropdowns."""
    return idea_service.facets(db)


@api.post("/ideas", status_code=201)
def api_idea_create(body: IdeaCreate, db: WMVDB = Depends(get_idea_db)) -> dict:
    fields = _cleaned(body)
    fields["hooks"] = [h.model_dump() if isinstance(h, HookIn) else h for h in body.hooks]
    try:
        return idea_service.detail(db, idea_service.create(db, fields))
    except _IDEA_ERRORS as e:
        raise _idea_errors(e) from e


@api.post("/ideas/from-reel", status_code=202)
def api_idea_from_reel(body: FromReelIn, request: Request, db: WMVDB = Depends(get_idea_db)) -> dict:
    from .blueprint import MediaError

    via = "kronus" if auth.valid_bearer(request.headers.get("authorization")) else "web"
    try:
        return idea_jobs.start_from_reel(db, url=body.url, reel_node_id=body.reel_node_id, ref_id=body.ref_id,
                                         content_type=body.content_type, city=body.city, created_via=via,
                                         match=body.match)
    except idea_jobs.NotAnalysed as e:
        raise HTTPException(409, str(e)) from e
    except idea_jobs.SourceError as e:
        raise HTTPException(404 if "not found" in str(e) else 400, str(e)) from e
    except MediaError as e:
        raise HTTPException(400, str(e)) from e
    except jobs.CapReached as e:
        raise HTTPException(429, str(e)) from e


@api.post("/ideas/breakdown-missing", status_code=202)
def api_breakdown_missing(db: WMVDB = Depends(get_idea_db)) -> dict:
    """Queue `idea_breakdown` for every made idea with an empty breakdown field. Returns {job_ids, ideas, capped}."""
    queued, job_ids, capped = [], [], False
    for item in idea_jobs.ideas_missing_breakdown(db):
        try:
            job_ids.append(jobs.enqueue_idea_breakdown(db, item["id"]))
        except jobs.CapReached:
            capped = True
            break
        queued.append(item)
    return {"job_ids": job_ids, "ideas": queued, "capped": capped}


@api.post("/ideas/{idea_id}/breakdown", status_code=202)
def api_idea_breakdown(idea_id: int, response: Response, db: WMVDB = Depends(get_idea_db)) -> dict:
    """Queue `idea_breakdown` for one idea (job result.filled). 200 with job_id null when no field is empty."""
    try:
        idea_service.feature_row(db, idea_id)
        empty = idea_jobs.empty_breakdown_fields(ideas_store.to_public(db.get_node(idea_id)))
        if not empty:
            response.status_code = 200
            return {"job_id": None, "empty": []}
        return {"job_id": jobs.enqueue_idea_breakdown(db, idea_id), "empty": empty}
    except _IDEA_ERRORS as e:
        raise _idea_errors(e) from e
    except jobs.CapReached as e:
        raise HTTPException(429, str(e)) from e


@api.get("/ideas/{idea_id}")
def api_idea_get(idea_id: int, db: WMVDB = Depends(get_idea_db)) -> dict:
    try:
        return idea_service.detail(db, idea_id)
    except _IDEA_ERRORS as e:
        raise _idea_errors(e) from e


@api.patch("/ideas/{idea_id}")
def api_idea_patch(idea_id: int, body: IdeaPatch, db: WMVDB = Depends(get_idea_db)) -> dict:
    try:
        idea_service.patch(db, idea_id, _cleaned(body))
        return idea_service.detail(db, idea_id)
    except _IDEA_ERRORS as e:
        raise _idea_errors(e) from e


@api.delete("/ideas/{idea_id}")
def api_idea_delete(idea_id: int, force: int = Query(0, ge=0, le=1), db: WMVDB = Depends(get_idea_db)) -> dict:
    """Soft delete: the idea's status becomes rejected and it leaves every list. 409 when it has outputs, unless ?force=1."""
    try:
        return idea_service.soft_delete(db, idea_id, bool(force))
    except _IDEA_ERRORS as e:
        raise _idea_errors(e) from e


@api.post("/ideas/{idea_id}/outputs", status_code=201)
def api_output_add(idea_id: int, body: OutputIn, response: Response, db: WMVDB = Depends(get_idea_db)) -> dict:
    """Record a finished video (a file already in the library folder) or carousel (an id under library/carousels)
    against an existing idea. 201 for a new output, 200 with the existing one when it was recorded before."""
    try:
        if body.kind == "carousel":
            if not body.carousel:
                raise library.OutputError("carousel: the carousel id is required")
            output, created = library.register_carousel(db, idea_id, body.carousel, body.city, body.design,
                                                        body.script_id)
        else:
            if not body.file:
                raise library.OutputError("file: the video file name is required")
            output, created = library.register_video(db, idea_id, body.file, body.city, body.script_id, body.design,
                                                  body.cut, body.hook)
    except library.OutputError as e:
        raise HTTPException(e.status, str(e)) from e
    response.status_code = 201 if created else 200
    code = output["code"]
    idea = ideas_store.to_public(db.get_node(idea_id))
    return {**output, "code": code, "created": created, "stage": idea["stage"], "idea_code": idea["code"],
            "legacy_code": output["legacy_code"],
            "links": {"library": f"library#{code}", "ideas": f"ideas#{idea['code']}"}}


@api.post("/ideas/{idea_id}/hooks", status_code=201)
def api_hook_add(idea_id: int, body: HookIn, db: WMVDB = Depends(get_idea_db)) -> dict:
    try:
        return idea_service.add_hook(db, idea_id, body.line, body.type, body.sub)
    except _IDEA_ERRORS as e:
        raise _idea_errors(e) from e


@api.post("/ideas/{idea_id}/hooks/suggest", status_code=202)
def api_hooks_suggest(idea_id: int, body: SuggestIn | None = None, db: WMVDB = Depends(get_idea_db)) -> dict:
    """Queue a `hooks_more` job: the model writes n new hook lines, appended unstarred (job result.added)."""
    try:
        idea_service.feature_row(db, idea_id)
        return {"job_id": jobs.enqueue_hooks_more(db, idea_id, (body or SuggestIn()).n)}
    except _IDEA_ERRORS as e:
        raise _idea_errors(e) from e
    except jobs.CapReached as e:
        raise HTTPException(429, str(e)) from e


@api.patch("/ideas/{idea_id}/hooks/{hook_id}")
def api_hook_patch(idea_id: int, hook_id: str, body: HookPatch, db: WMVDB = Depends(get_idea_db)) -> dict:
    try:
        return idea_service.update_hook(db, idea_id, hook_id, _cleaned(body))
    except _IDEA_ERRORS as e:
        raise _idea_errors(e) from e


@api.delete("/ideas/{idea_id}/hooks/{hook_id}")
def api_hook_delete(idea_id: int, hook_id: str, db: WMVDB = Depends(get_idea_db)) -> dict:
    try:
        return {"ok": True, "hooks": idea_service.delete_hook(db, idea_id, hook_id)}
    except _IDEA_ERRORS as e:
        raise _idea_errors(e) from e


@api.post("/ideas/{idea_id}/hooks/{hook_id}/star")
def api_hook_star(idea_id: int, hook_id: str, db: WMVDB = Depends(get_idea_db)) -> dict:
    try:
        return {"ok": True, "hooks": idea_service.star_hook(db, idea_id, hook_id)}
    except _IDEA_ERRORS as e:
        raise _idea_errors(e) from e


router.include_router(api)
