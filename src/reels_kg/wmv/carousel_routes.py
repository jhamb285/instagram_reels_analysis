"""Carousel studio API (see carousel_studio.py).

- `page` routes (/wmv/api/carousel-studio/*): a session cookie or the bearer token, like the other library endpoints.
- `worker` routes (/wmv/api/carousel-worker/*): the Mac worker. Always the bearer token, even with WMV_AUTH_DISABLED,
  because they accept files and spec text that end up on the Library page.
"""
from __future__ import annotations

import json
from typing import Iterator, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, StrictInt
from starlette.concurrency import run_in_threadpool

from . import auth, carousel_studio as studio, config, store
from .db import WMVDB
from .routes import get_db as _plain_db  # noqa: F401  keep before relay_routes: routes.py imports relay_routes at its end
from .relay_routes import require_bearer  # noqa: I001

City = Literal["dubai", "bangalore"]
Motion = Literal["none", "cover", "all"]

page = APIRouter(prefix="/api/carousel-studio", tags=["wmv-carousel-studio"], dependencies=[Depends(auth.require_auth)])
worker = APIRouter(prefix="/api/carousel-worker", tags=["wmv-carousel-worker"], dependencies=[Depends(require_bearer)])


def get_db() -> Iterator[WMVDB]:
    """The content DB with the script/output tables and columns this module reads (store.ensure_schema)."""
    db = WMVDB(config.WMV_DB_PATH)
    try:
        store.ensure_schema(db)
        yield db
    finally:
        db.close()


def _http(e: studio.StudioError) -> HTTPException:
    return HTTPException(e.status, str(e))


class RenderIn(BaseModel):
    script_id: str = Field(max_length=80)
    city: City
    design: str = Field(max_length=60)
    motion: Motion = "none"


class ClaimIn(BaseModel):
    worker: str = Field("mac", max_length=100)


class UploadStartIn(BaseModel):
    script_id: str = Field(max_length=80)
    city: str = Field(max_length=20)
    design: str = Field(max_length=60)
    size: StrictInt
    sha256: str = Field(max_length=64)
    meta: dict | None = None


class FailIn(BaseModel):
    error: str = Field("render failed", max_length=studio.ERROR_MAX_CHARS)


# ── Page ──

@page.get("/scripts")
def api_scripts(city: City | None = Query(None), db: WMVDB = Depends(get_db)) -> dict:
    return studio.list_scripts(city, db)


@page.get("/scripts/{script_id}")
def api_script(script_id: str, db: WMVDB = Depends(get_db)) -> dict:
    script = studio.get_script(script_id, db)
    if script is None:
        raise HTTPException(404, "No such script")
    return script


@page.get("/designs")
def api_designs() -> dict:
    items = studio.designs()
    return {"designs": items, "groups": studio.design_groups(items)}


@page.get("/matrix")
def api_matrix(city: City = Query("dubai"), db: WMVDB = Depends(get_db)) -> dict:
    return studio.matrix(city, db)


@page.get("/for-idea/{idea_id}")
def api_for_idea(idea_id: int, db: WMVDB = Depends(get_db)) -> dict:
    """The idea page's Create-content panel in one call (see carousel_studio.for_idea)."""
    row = db.get_node(idea_id)
    if row is None or row["type"] != "idea":
        raise HTTPException(404, f"Idea {idea_id} not found")
    return studio.for_idea(db, idea_id)


@page.get("/pair/{script_id}/{city}/{design}")
def api_pair(script_id: str, city: str, design: str, db: WMVDB = Depends(get_db)) -> dict:
    try:
        return studio.pair_state(script_id, city, design, db)
    except studio.StudioError as e:
        raise _http(e) from e


@page.post("/render-requests", status_code=202)
def api_create_render(body: RenderIn, db: WMVDB = Depends(get_db)) -> dict:
    try:
        request, created = studio.create_request(db, body.script_id, body.city, body.design, body.motion)
    except studio.StudioError as e:
        raise _http(e) from e
    return {"request": request, "created": created}


@page.get("/render-requests")
def api_list_render(status: Literal["queued", "rendering", "done", "failed"] | None = Query(None),
                    limit: int = Query(50, ge=1, le=200), db: WMVDB = Depends(get_db)) -> dict:
    return {"requests": studio.list_requests(db, status, limit)}


@page.get("/render-requests/{request_id}")
def api_get_render(request_id: int, db: WMVDB = Depends(get_db)) -> dict:
    request = studio.get_request(db, request_id)
    if request is None:
        raise HTTPException(404, "No such render request")
    return request


# ── Worker ──

@worker.post("/claim")
def api_claim(body: ClaimIn, db: WMVDB = Depends(get_db)) -> dict:
    return {"request": studio.claim_next(db, body.worker)}


@worker.post("/{request_id}/complete")
def api_complete(request_id: int, db: WMVDB = Depends(get_db)) -> dict:
    try:
        return studio.complete_request(db, request_id)
    except studio.StudioError as e:
        raise _http(e) from e


@worker.post("/{request_id}/fail")
def api_fail(request_id: int, body: FailIn, db: WMVDB = Depends(get_db)) -> dict:
    try:
        return studio.fail_request(db, request_id, body.error)
    except studio.StudioError as e:
        raise _http(e) from e


def _check_length(request: Request, limit: int) -> None:
    """Refuse before reading the body: no Content-Length (chunked) or one over the limit."""
    declared = request.headers.get("content-length")
    if declared is None or not declared.isdigit():
        raise HTTPException(411, "Content-Length required")
    if int(declared) > limit:
        raise HTTPException(413, "Body too large")


async def _json_body(request: Request, limit: int) -> object:
    _check_length(request, limit)
    raw = await request.body()
    if len(raw) > limit:
        raise HTTPException(413, "Body too large")
    try:
        return json.loads(raw)
    except ValueError as e:
        raise HTTPException(400, "Body is not valid JSON") from e


@worker.get("/specs/{script_id}/{city}")
def api_get_spec(script_id: str, city: str, db: WMVDB = Depends(get_db)) -> dict:
    """The spec to render for (id, city): the one on the site (database), else the uploaded file; 404 when neither exists."""
    spec = studio.get_spec(script_id, city, db)
    if spec is None:
        raise HTTPException(404, "No spec for this script and city")
    return spec


@worker.put("/specs/{script_id}/{city}")
async def api_put_spec(script_id: str, city: str, request: Request, db: WMVDB = Depends(get_db)) -> dict:
    """Upsert a spec into the database (creating its idea and script when missing) and keep the file fallback."""
    spec = await _json_body(request, studio.MAX_SPEC_BYTES)
    try:
        ref = await run_in_threadpool(studio.save_spec, script_id, city, spec, db)
    except studio.StudioError as e:
        raise _http(e) from e
    return {"ok": True, "script_id": script_id, "city": city, "script": ref}


@worker.put("/designs")
async def api_put_designs(request: Request) -> dict:
    raw = await _json_body(request, studio.MAX_DESIGNS_BYTES)
    try:
        saved = studio.save_designs(raw)
    except studio.StudioError as e:
        raise _http(e) from e
    studio.clear_caches()
    return {"ok": True, "designs": len(saved)}


@worker.post("/upload")
async def api_upload(request: Request) -> dict:
    """multipart/form-data: script_id, city, design (fields), archive (zip or tar of the style folder), meta (meta.json)."""
    _check_length(request, studio.MAX_UPLOAD_BYTES + 2 * 1024 * 1024)
    try:
        form = await request.form(max_files=2, max_fields=8)
    except Exception as e:  # noqa: BLE001 — a malformed multipart body is the client's problem
        raise HTTPException(400, "Bad multipart body") from e
    try:
        fields = {k: form.get(k) for k in ("script_id", "city", "design")}
        archive, meta = form.get("archive"), form.get("meta")
        if not all(isinstance(v, str) for v in fields.values()) or not (hasattr(archive, "file") and hasattr(meta, "file")):
            raise HTTPException(400, "Send script_id, city, design, archive and meta")
        meta_raw = meta.file.read(studio.MAX_META_BYTES + 1)
        try:
            return await run_in_threadpool(studio.store_upload, fields["script_id"], fields["city"], fields["design"],
                                           archive.file, meta_raw)
        except studio.StudioError as e:
            raise _http(e) from e
    finally:
        await form.close()


# Chunked upload: the same install as /upload, in pieces of at most CHUNK_SIZE bytes (for proxies that cap the body).

@worker.post("/upload/start")
async def api_upload_start(request: Request) -> dict:
    body = await _json_body(request, studio.MAX_START_BODY)
    try:
        args = UploadStartIn.model_validate(body)
        return await run_in_threadpool(studio.start_upload, args.script_id, args.city, args.design, args.size, args.sha256, args.meta)
    except studio.StudioError as e:
        raise _http(e) from e
    except ValueError as e:  # pydantic ValidationError
        raise HTTPException(400, "Bad start body") from e


@worker.put("/upload/{upload_id}/{index}")
async def api_upload_chunk(upload_id: str, index: int, request: Request) -> dict:
    _check_length(request, studio.CHUNK_SIZE)
    body = await request.body()
    try:
        return await run_in_threadpool(studio.put_chunk, upload_id, index, body)
    except studio.StudioError as e:
        raise _http(e) from e


@worker.post("/upload/{upload_id}/finish")
async def api_upload_finish(upload_id: str) -> dict:
    try:
        return await run_in_threadpool(studio.finish_upload, upload_id)
    except studio.StudioError as e:
        raise _http(e) from e


@worker.post("/requeue-mine")
def api_requeue_mine(body: ClaimIn, db: WMVDB = Depends(get_db)) -> dict:
    return {"requeued": studio.requeue_worker(db, body.worker)}
