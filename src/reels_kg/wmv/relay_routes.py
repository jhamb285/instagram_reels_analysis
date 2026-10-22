"""Relay API for the Mac agent: claim an AI call, fetch its media, post the answer (see relay.py).

Always needs the bearer token, even with WMV_AUTH_DISABLED: these routes hand out media and accept answers
that become scripts.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import auth, relay
from .db import WMVDB
from .routes import get_db


def require_bearer(request: Request) -> None:
    if not auth.valid_bearer(request.headers.get("authorization")):
        raise HTTPException(status_code=401, detail="Bearer token required", headers={"WWW-Authenticate": "Bearer"})


router = APIRouter(prefix="/api/relay", tags=["wmv-relay"], dependencies=[Depends(require_bearer)])


class ClaimBody(BaseModel):
    agent: str = Field("mac", max_length=100)


class AnswerBody(BaseModel):
    text: str | None = Field(None, max_length=2_000_000)
    error: str | None = Field(None, max_length=2000)


@router.post("/claim")
def api_claim(body: ClaimBody, db: WMVDB = Depends(get_db)) -> dict:
    return {"request": relay.claim(db, body.agent)}


@router.get("/{request_id}/media/{index}")
def api_media(request_id: int, index: int, db: WMVDB = Depends(get_db)) -> FileResponse:
    path = relay.media_path(db, request_id, index)
    if path is None:
        raise HTTPException(404, "No such media (or the request is not claimed)")
    return FileResponse(path)


@router.post("/{request_id}/answer")
def api_answer(request_id: int, body: AnswerBody, db: WMVDB = Depends(get_db)) -> dict:
    if not body.text and not body.error:
        raise HTTPException(400, "Send text or error")
    if not relay.answer(db, request_id, body.text, body.error):
        raise HTTPException(409, "Request already finished or unknown")
    return {"ok": True}
