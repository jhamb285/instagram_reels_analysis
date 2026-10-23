"""/wmv routes for the copier and script studio (P2/P3): ingest, jobs, refs, scripts, review, export.

A separate router (mounted next to routes.router in web/app.py) so routes.py stays untouched.
Pages need a session cookie; /wmv/api/* takes a session or the Kronus bearer token.
All URLs are relative under /wmv (served over plain http on the server).
"""
from __future__ import annotations

import re
from contextlib import asynccontextmanager
from typing import AsyncIterator, Iterator, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from . import auth, config, jobs, library, store
from .db import WMVDB
from .export import ExportError, export_all, export_script, mark_exported
from .review import ReviewError, review_script
from .routes import _secure
from .styles import catalogue_json



@asynccontextmanager
async def _lifespan(_app: object) -> AsyncIterator[None]:
    """Start the background job worker when WMV_WORKER=1; stop it on shutdown."""
    jobs.start_worker()
    try:
        yield
    finally:
        jobs.stop_worker()


router = APIRouter(prefix="/wmv", tags=["wmv-content"], lifespan=_lifespan)


def get_content_db() -> Iterator[WMVDB]:
    db = WMVDB(config.WMV_DB_PATH)
    try:
        store.ensure_schema(db)
        yield db
    finally:
        db.close()


def _source(request: Request) -> str:
    return "kronus" if auth.valid_bearer(request.headers.get("authorization")) else "web"


# ── Pages ──

def _page(request: Request, name: str) -> Response:
    if not auth.is_authenticated(request):
        return RedirectResponse("/wmv/login", status_code=303)
    return _secure(HTMLResponse((config.STATIC_DIR / name).read_text(encoding="utf-8")))


@router.get("/copy", response_class=HTMLResponse)
def copy_page(request: Request) -> Response:
    return _page(request, "copy.html")


@router.get("/scripts", response_class=HTMLResponse)
def scripts_page(request: Request) -> Response:
    return _page(request, "scripts.html")


@router.get("/library", response_class=HTMLResponse)
def library_page(request: Request) -> Response:
    return _page(request, "library.html")


@router.get("/nav.js", include_in_schema=False)
def nav_js() -> Response:
    body = (config.STATIC_DIR / "nav.js").read_text(encoding="utf-8")
    return Response(body, media_type="application/javascript",
                    headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})


_THUMB_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}\.jpg$")


@router.get("/media/thumbs/{name}", include_in_schema=False)
def thumbnail(name: str, request: Request) -> Response:
    if not auth.is_authenticated(request):
        raise HTTPException(401, "Login required")
    if not _THUMB_RE.match(name):
        raise HTTPException(404, "Not found")
    path = config.WMV_MEDIA_DIR / "thumbs" / name
    if not path.is_file():
        raise HTTPException(404, "Not found")
    return FileResponse(path, media_type="image/jpeg")


@router.get("/media/library/{name}", include_in_schema=False)
def library_video(name: str, request: Request) -> Response:
    """A library video (WMV_LIBRARY_DIR). FileResponse answers Range requests, so <video> can seek."""
    if not auth.is_authenticated(request):
        raise HTTPException(401, "Login required")
    path = library.video_path(name)
    if path is None:
        raise HTTPException(404, "Not found")
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "private, max-age=86400"})


@router.get("/media/library-posters/{name}", include_in_schema=False)
def library_poster(name: str, request: Request) -> Response:
    if not auth.is_authenticated(request):
        raise HTTPException(401, "Login required")
    path = library.poster_path(name)
    if path is None:
        raise HTTPException(404, "Not found")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


# ── API ──

api = APIRouter(prefix="/api", dependencies=[Depends(auth.require_auth)])

City = Literal["dubai", "bangalore"]


class ReelIn(BaseModel):
    url: str = Field(min_length=8, max_length=500)
    auto_script: bool = True
    city: City = "dubai"


class ProfileIn(BaseModel):
    handle: str = Field(min_length=1, max_length=200)
    limit: int = Field(10, ge=1, le=30)
    city: City = "dubai"


class GenerateIn(BaseModel):
    ref_id: int | None = None
    idea_id: int | None = None
    brief: str | None = Field(None, max_length=4000)
    angle_id: int | None = None
    persona_id: int | None = None
    city: City = "dubai"


class ReviewIn(BaseModel):
    action: Literal["approve", "reject", "regenerate"]
    notes: str | None = Field(None, max_length=2000)
    hook_pick: Literal["a", "b", "c"] | None = None
    reason_tag: str = Field("", max_length=60)


def _cap_error(e: jobs.CapReached) -> HTTPException:
    return HTTPException(429, str(e))


@api.post("/ingest/reel", status_code=202)
def ingest_reel(body: ReelIn, request: Request, db: WMVDB = Depends(get_content_db)) -> dict:
    from .blueprint import MediaError

    try:
        return jobs.enqueue_reel(db, body.url, auto_script=body.auto_script, city=body.city, created_via=_source(request))
    except MediaError as e:
        raise HTTPException(400, str(e)) from e
    except jobs.CapReached as e:
        raise _cap_error(e) from e


@api.post("/ingest/profile", status_code=202)
def ingest_profile(body: ProfileIn, request: Request, db: WMVDB = Depends(get_content_db)) -> dict:
    from .profile import ProviderError

    try:
        return jobs.enqueue_profile(db, body.handle, body.limit, city=body.city, created_via=_source(request))
    except ProviderError as e:
        raise HTTPException(400, str(e)) from e
    except jobs.CapReached as e:
        raise _cap_error(e) from e


@api.get("/jobs/{job_id}")
def get_job(job_id: int, db: WMVDB = Depends(get_content_db)) -> dict:
    job = store.get_job(db, job_id)
    if job is None:
        raise HTTPException(404, f"Job {job_id} not found")
    return job


@api.get("/refs")
def list_refs(status: str | None = Query(None), limit: int = Query(100, ge=1, le=500),
              db: WMVDB = Depends(get_content_db)) -> list[dict]:
    return store.list_refs(db, status=status, limit=limit)


@api.get("/refs/{ref_id}")
def get_ref(ref_id: int, db: WMVDB = Depends(get_content_db)) -> dict:
    ref = store.get_ref(db, ref_id)
    if ref is None:
        raise HTTPException(404, f"Reference {ref_id} not found")
    ref["scripts"] = [s for s in store.list_scripts(db, limit=500) if s["reference_id"] == ref_id]
    return ref


@api.post("/scripts/generate", status_code=202)
def generate(body: GenerateIn, request: Request, db: WMVDB = Depends(get_content_db)) -> dict:
    given = [k for k in ("ref_id", "idea_id", "brief") if getattr(body, k)]
    if len(given) != 1:
        raise HTTPException(400, "Give exactly one of ref_id, idea_id or brief")
    if body.ref_id:
        ref = store.get_ref(db, body.ref_id)
        if ref is None or ref["status"] != "blueprinted":
            raise HTTPException(409, f"Reference {body.ref_id} has no blueprint yet")
    if body.idea_id and db.get_node(body.idea_id) is None:
        raise HTTPException(404, f"Idea node {body.idea_id} not found")
    try:
        queued = jobs.enqueue_script(db, {**body.model_dump(exclude_none=True), "created_via": _source(request)})
    except jobs.CapReached as e:
        raise _cap_error(e) from e
    return {"job_id": queued["script_job_id"], "script_id": queued["script_id"]}


@api.get("/scripts")
def list_scripts(status: str | None = Query(None), limit: int = Query(100, ge=1, le=500),
                 db: WMVDB = Depends(get_content_db)) -> list[dict]:
    return store.list_scripts(db, status=status, limit=limit)


@api.get("/scripts/{script_id}")
def get_script(script_id: int, db: WMVDB = Depends(get_content_db)) -> dict:
    script = store.get_script(db, script_id)
    if script is None:
        raise HTTPException(404, f"Script {script_id} not found")
    latest = db.conn.execute("SELECT id, status, stage, error FROM jobs WHERE script_id=? ORDER BY id DESC LIMIT 1",
                             (script_id,)).fetchone()
    script["latest_job"] = dict(latest) if latest else None
    return script


@api.post("/scripts/{script_id}/review")
def review(script_id: int, body: ReviewIn, request: Request, db: WMVDB = Depends(get_content_db)) -> dict:
    try:
        return review_script(db, script_id, body.action, notes=body.notes, hook_pick=body.hook_pick,
                             reason_tag=body.reason_tag, source=_source(request))
    except ReviewError as e:
        raise HTTPException(404 if "not found" in str(e) else 400, str(e)) from e
    except jobs.CapReached as e:
        raise _cap_error(e) from e


@api.get("/scripts/{script_id}/export")
def export(script_id: int, db: WMVDB = Depends(get_content_db)) -> JSONResponse:
    try:
        data = export_script(db, script_id)
    except ExportError as e:
        raise HTTPException(404 if "not found" in str(e) else 409, str(e)) from e
    return JSONResponse(data, headers={"Content-Disposition": f'inline; filename="{data["key"]}.json"'})


@api.post("/scripts/{script_id}/mark-exported")
def mark_script_exported(script_id: int, request: Request, db: WMVDB = Depends(get_content_db)) -> dict:
    """Called by pull-approved.mjs after it merged the script into vo-scripts.json. Idempotent."""
    try:
        return mark_exported(db, script_id, source=_source(request))
    except ExportError as e:
        raise HTTPException(404 if "not found" in str(e) else 409, str(e)) from e


@api.get("/exports")
def exports(status: Literal["approved"] | None = Query(None), db: WMVDB = Depends(get_content_db)) -> dict:
    """{key: vo-scripts entry}. Default: approved + exported scripts. ?status=approved: the bundle of
    approved scripts not yet exported (what pull-approved.mjs merges, then marks exported)."""
    return export_all(db, statuses=("approved",) if status == "approved" else None)


@api.get("/library")
def library_api(db: WMVDB = Depends(get_content_db)) -> dict:
    return library.library(db)


@api.get("/library/wall")
def library_wall(db: WMVDB = Depends(get_content_db)) -> dict:
    return library.wall(db)


class LibraryNoteIn(BaseModel):
    file: str = Field(..., max_length=160)
    text: str = Field("", max_length=library.NOTE_MAX_CHARS)


@api.put("/library/notes")
def library_note_save(body: LibraryNoteIn, db: WMVDB = Depends(get_content_db)) -> dict:
    try:
        return library.save_note(db, body.file, body.text)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e


@api.get("/library/notes")
def library_notes(db: WMVDB = Depends(get_content_db)) -> dict:
    """Arpit's spoken views per video, for refining the scripts."""
    return {"notes": library.notes(db)}


@api.get("/styles")
def styles() -> list[dict]:
    return catalogue_json()


router.include_router(api)
