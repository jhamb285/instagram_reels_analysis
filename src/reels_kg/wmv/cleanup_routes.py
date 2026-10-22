"""/wmv/cleanup: pick a node type, see what each item means and links to, remove or restore items."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from . import auth, cleanup
from .db import WMVDB
from .ideas_routes import _page
from .routes import get_db

router = APIRouter(tags=["wmv-cleanup"])


@router.get("/cleanup", response_class=HTMLResponse)
def cleanup_page(request: Request) -> Response:
    return _page(request, "cleanup.html")


api = APIRouter(prefix="/api", dependencies=[Depends(auth.require_auth)])


class IdsBody(BaseModel):
    ids: list[int] = Field(..., min_length=1, max_length=1000)
    note: str = Field("", max_length=500)


@api.get("/cleanup/types")
def api_types(db: WMVDB = Depends(get_db)) -> list[dict]:
    return cleanup.type_counts(db)


@api.get("/cleanup")
def api_list(type: str = Query(..., description="Node type"), db: WMVDB = Depends(get_db)) -> dict:
    try:
        return cleanup.list_type(db, type)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@api.post("/cleanup/remove")
def api_remove(body: IdsBody, db: WMVDB = Depends(get_db)) -> dict:
    return {"removed": cleanup.remove(db, body.ids, body.note)}


@api.post("/cleanup/restore")
def api_restore(body: IdsBody, db: WMVDB = Depends(get_db)) -> dict:
    return {"restored": cleanup.restore(db, body.ids)}


router.include_router(api)
