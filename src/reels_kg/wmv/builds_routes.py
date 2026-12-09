"""Video build API: the site's side (session or bearer) and the Mac worker's side (bearer only), docs/builder-api.md.

The worker routes live under /api/builds/ too; they accept the bearer token only, even with WMV_AUTH_DISABLED, because
they take files that end up on the Library page.
"""
from __future__ import annotations

import json
from typing import Iterator, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import auth, build_files, builds, config, script_ops, store
from .db import WMVDB
from .routes import get_db as _plain_db  # noqa: F401  keep before relay_routes: routes.py imports relay_routes at its end
from .relay_routes import require_bearer  # noqa: I001

page = APIRouter(prefix="/api", tags=["wmv-builds"], dependencies=[Depends(auth.require_auth)])
worker = APIRouter(prefix="/api/builds", tags=["wmv-builder-worker"], dependencies=[Depends(require_bearer)])
media = APIRouter(tags=["wmv-builds-media"])


def get_db() -> Iterator[WMVDB]:
    db = WMVDB(config.WMV_DB_PATH)
    try:
        store.ensure_schema(db)
        yield db
    finally:
        db.close()


def _run(call, *args, **kwargs):  # noqa: ANN001, ANN202
    try:
        return call(*args, **kwargs)
    except builds.BuildError as e:
        raise HTTPException(e.status, str(e)) from e
    except script_ops.ScriptOpError as e:
        raise HTTPException(e.status, str(e)) from e


class RebuildIn(BaseModel):
    script_id: int = Field(ge=1)


class NewBuildIn(BaseModel):
    hook: Literal["a", "b", "c"] | None = None
    city: Literal["dubai", "bangalore"] = "dubai"
    style: str | None = Field(None, max_length=60)


class RejectIn(BaseModel):
    note: str = Field("", max_length=600)


class StateIn(BaseModel):
    state: Literal["made"]


class ProjectIn(BaseModel):
    project_dir: str = Field(max_length=300)


class LookIn(BaseModel):
    design: str = Field(min_length=1, max_length=60)
    city: Literal["dubai", "bangalore"]
    note: str = Field("", max_length=300)


# ── the site ──

@page.post("/pieces/{output_id}/rebuild", status_code=201)
def api_rebuild(output_id: int, body: RebuildIn, db: WMVDB = Depends(get_db)) -> dict:
    return _run(builds.queue_rebuild, db, output_id, body.script_id)


@page.post("/pieces/{output_id}/render-edit", status_code=201)
def api_render_edit(output_id: int, db: WMVDB = Depends(get_db)) -> dict:
    """Render the video's project as it stands (after an edit in the editor) into a new piece. No AI."""
    return _run(builds.queue_direct, db, output_id)


@page.get("/pieces/{output_id}/editor")
def api_piece_editor(output_id: int, db: WMVDB = Depends(get_db)) -> dict:
    return _run(builds.piece_editor_info, db, output_id)


@page.put("/pieces/{output_id}/project")
def api_piece_project(output_id: int, body: ProjectIn, db: WMVDB = Depends(get_db)) -> dict:
    return _run(builds.set_piece_project, db, output_id, body.project_dir)


@page.post("/pieces/{output_id}/state")
def api_piece_state(output_id: int, body: StateIn, db: WMVDB = Depends(get_db)) -> dict:
    return _run(builds.set_piece_state, db, output_id, body.state)


@page.post("/scripts/{script_id}/build", status_code=201)
def api_build_new(script_id: int, request: Request, body: NewBuildIn | None = None, db: WMVDB = Depends(get_db)) -> dict:
    """A new reel: approve the script (and pick the hook and look, as Send to build did), then queue the build."""
    body = body or NewBuildIn()
    source = "kronus" if auth.valid_bearer(request.headers.get("authorization")) else "web"
    style = body.style
    if style == builds.REFERENCE_STYLE:  # matched to the source reel: checked first, and the script keeps its own look
        _run(builds.check_reference, db, script_id)
        style = None
    _run(script_ops.send_to_build, db, script_id, style, body.hook, source)
    return _run(builds.queue_new_reel, db, script_id, body.hook, body.city, body.style)


@page.post("/scripts/{script_id}/build-carousel", status_code=201)
def api_build_carousel(script_id: int, db: WMVDB = Depends(get_db)) -> dict:
    """A carousel made from a picture-led reference: queue the build that generates its pictures (two slides first)."""
    return _run(builds.queue_carousel_match, db, script_id)


@page.post("/scripts/{script_id}/look-approval", status_code=201)
def api_look(script_id: int, body: LookIn, db: WMVDB = Depends(get_db)) -> dict:
    return _run(builds.approve_carousel_look, db, script_id, body.design, body.city, body.note)


@page.get("/builds")
def api_builds(idea_id: int | None = Query(None), status: str | None = Query(None, max_length=20),
               limit: int = Query(60, ge=1, le=200), db: WMVDB = Depends(get_db)) -> dict:
    return {"builds": builds.list_builds(db, idea_id, status, limit), "limits": builds.limits_view(db)}


@page.get("/builds/limits")
def api_limits(request: Request, db: WMVDB = Depends(get_db)) -> dict:
    """The worker asks before claiming (bearer: counts as a sign of life); the page shows the same numbers."""
    if auth.valid_bearer(request.headers.get("authorization")):
        builds.touch_worker(db)
    return builds.limits_view(db)


@page.get("/builds/events")
def api_events(since: int = Query(0, ge=0), db: WMVDB = Depends(get_db)) -> dict:
    return {"events": builds.events_since(db, since)}


@page.get("/builds/{build_id}")
def api_build(build_id: int, db: WMVDB = Depends(get_db)) -> dict:
    return _run(builds.get_build, db, build_id)


@page.post("/builds/{build_id}/storyboards/{storyboard_id}/approve")
def api_approve(build_id: int, storyboard_id: int, db: WMVDB = Depends(get_db)) -> dict:
    return _run(builds.approve_storyboard, db, build_id, storyboard_id)


@page.post("/builds/{build_id}/storyboards/{storyboard_id}/reject")
def api_reject(build_id: int, storyboard_id: int, body: RejectIn, db: WMVDB = Depends(get_db)) -> dict:
    _run(builds._storyboard, db, build_id, storyboard_id)  # noqa: SLF001  404 for a wrong pair
    return _run(builds.reject_storyboards, db, build_id, body.note)


@page.post("/builds/{build_id}/cancel")
def api_cancel(build_id: int, db: WMVDB = Depends(get_db)) -> dict:
    return _run(builds.cancel, db, build_id)


@page.post("/builds/{build_id}/retry")
def api_retry(build_id: int, db: WMVDB = Depends(get_db)) -> dict:
    return _run(builds.retry, db, build_id)


@media.get("/media/builds/{build_id}/{name}", include_in_schema=False)
def build_image(build_id: int, name: str, request: Request) -> Response:
    if not auth.is_authenticated(request):
        raise HTTPException(401, "Login required")
    path = build_files.image_path(build_id, name)
    if path is None:
        raise HTTPException(404, "Not found")
    return FileResponse(path, media_type="image/png" if name.lower().endswith(".png") else "image/jpeg",
                        headers={"Cache-Control": "private, max-age=3600"})


# ── the Mac worker ──

class ClaimIn(BaseModel):
    worker: str = Field("mac", max_length=100)


class HeartbeatIn(BaseModel):
    stage: str = Field("", max_length=200)
    log_tail: str = Field("", max_length=20000)


class StoryboardIn(BaseModel):
    option: str = Field(max_length=2)
    title: str = Field("", max_length=300)
    note: str = Field("", max_length=2000)
    files: list[str] = Field(max_length=20)


class VideoIn(BaseModel):
    file: str = Field(max_length=200)
    city: str = Field("dubai", max_length=20)
    duration_s: float | None = None
    project_dir: str | None = Field(None, max_length=300)


class CarouselIn(BaseModel):
    studio_id: str = Field(max_length=80)
    city: Literal["dubai", "bangalore"]
    design: str = Field("panel-grid", max_length=60)
    credits_left: float | None = None


class FinishIn(BaseModel):
    status: Literal["done", "failed", "waiting_approval"]
    error: str = Field("", max_length=2000)


def _check_length(request: Request, limit: int) -> None:
    declared = request.headers.get("content-length")
    if declared is None or not declared.isdigit():
        raise HTTPException(411, "Content-Length required")
    if int(declared) > limit:
        raise HTTPException(413, "Body too large")


async def _json(request: Request, limit: int = 4096) -> dict:
    _check_length(request, limit)
    try:
        value = json.loads(await request.body() or b"{}")
    except ValueError as e:
        raise HTTPException(400, "Body is not valid JSON") from e
    if not isinstance(value, dict):
        raise HTTPException(400, "Body must be a JSON object")
    return value


@worker.post("/claim")
def api_claim(body: ClaimIn, db: WMVDB = Depends(get_db)):  # noqa: ANN201
    build = _run(builds.claim, db, body.worker)
    return {"build": build} if build else Response(status_code=204)


@worker.post("/{build_id}/heartbeat")
def api_heartbeat(build_id: int, body: HeartbeatIn, db: WMVDB = Depends(get_db)) -> dict:
    return _run(builds.heartbeat, db, build_id, body.stage, body.log_tail)


@worker.post("/{build_id}/files/{name}/start")
async def api_file_start(build_id: int, name: str, request: Request, db: WMVDB = Depends(get_db)) -> dict:
    body = await _json(request)
    _run(builds.touch_claimed, db, build_id)
    return await run_in_threadpool(_run, build_files.start, build_id, name, body.get("size"), body.get("sha256"))


@worker.put("/{build_id}/files/{name}/{upload_id}/{index}")
async def api_file_chunk(build_id: int, name: str, upload_id: str, index: int, request: Request,
                         db: WMVDB = Depends(get_db)) -> dict:
    _check_length(request, build_files.CHUNK_SIZE)
    data = await request.body()
    _run(builds.touch_claimed, db, build_id)
    return await run_in_threadpool(_run, build_files.put_chunk, build_id, name, upload_id, index, data)


@worker.post("/{build_id}/files/{name}/{upload_id}/finish")
async def api_file_finish(build_id: int, name: str, upload_id: str, db: WMVDB = Depends(get_db)) -> dict:
    _run(builds.touch_claimed, db, build_id)
    return await run_in_threadpool(_run, build_files.finish, build_id, name, upload_id)


@worker.post("/{build_id}/storyboard")
def api_storyboard(build_id: int, body: StoryboardIn, db: WMVDB = Depends(get_db)) -> dict:
    _run(builds.add_storyboard, db, build_id, body.option, body.title, body.note, body.files)
    return {}


@worker.post("/{build_id}/video")
def api_video(build_id: int, body: VideoIn, db: WMVDB = Depends(get_db)) -> dict:
    return _run(builds.register_video, db, build_id, body.file, body.city, body.duration_s, body.project_dir)


@worker.post("/{build_id}/carousel")
def api_carousel(build_id: int, body: CarouselIn, db: WMVDB = Depends(get_db)) -> dict:
    return _run(builds.register_carousel, db, build_id, body.studio_id, body.city, body.design, body.credits_left)


@worker.post("/{build_id}/finish")
def api_finish(build_id: int, body: FinishIn, db: WMVDB = Depends(get_db)) -> dict:
    return _run(builds.finish, db, build_id, body.status, body.error)
