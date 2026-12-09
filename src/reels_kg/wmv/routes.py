"""/wmv router: login page, Galaxy mind map page and the read-only graph API."""
from __future__ import annotations

import html
from typing import Iterator

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from . import auth, categories, config, ideas_store
from .db import NODE_TYPES, WMVDB

router = APIRouter(prefix="/wmv", tags=["wmv"])

_SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}


def _secure(response: Response) -> Response:
    response.headers.update(_SECURITY_HEADERS)
    return response


def get_db() -> Iterator[WMVDB]:
    db = WMVDB(config.WMV_DB_PATH)
    try:
        db.migrate()
        yield db
    finally:
        db.close()


_LOGIN_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<link rel="icon" href="data:,"><title>WMV Content</title>
<style>
:root{{--bg:#0a0a0f;--surface:#12121a;--border:#1e1e2e;--text:#e0e0e8;--dim:#8888a0;--accent:#f4c430;--err:#f87171}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:-apple-system,'Inter',sans-serif;background:var(--bg);color:var(--text);min-height:100vh;display:grid;place-items:center;padding:16px}}
form{{width:100%;max-width:340px;background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:28px}}
h1{{font-size:18px;margin-bottom:4px}} p{{color:var(--dim);font-size:13px;margin-bottom:20px}}
input{{width:100%;padding:10px 12px;background:var(--bg);border:1px solid var(--border);border-radius:8px;color:var(--text);font-size:15px}}
input:focus{{outline:none;border-color:var(--accent)}}
button{{width:100%;margin-top:14px;padding:10px;border:0;border-radius:8px;background:var(--accent);color:#111;font-weight:600;font-size:15px;cursor:pointer}}
.err{{color:var(--err);font-size:13px;margin-top:12px}}
</style></head><body>
<form method="post" action="login" autocomplete="off">
<h1>WMV Content</h1><p>Mind map and script studio</p>
<input type="password" name="password" placeholder="Password" autofocus required>
<button type="submit">Sign in</button>{error}
</form></body></html>"""


def _login_page(error: str = "", status_code: int = 200) -> HTMLResponse:
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    return _secure(HTMLResponse(_LOGIN_HTML.format(error=err), status_code=status_code))  # type: ignore[return-value]


# ── Pages ──

@router.get("", include_in_schema=False)
def wmv_root_redirect() -> RedirectResponse:
    return RedirectResponse("/wmv/", status_code=307)


@router.get("/", response_class=HTMLResponse)
def mindmap_page(request: Request) -> Response:
    if not auth.is_authenticated(request):
        return RedirectResponse("/wmv/login", status_code=303)
    return _secure(HTMLResponse((config.STATIC_DIR / "mindmap.html").read_text()))


@router.get("/login", response_class=HTMLResponse)
def login_page() -> Response:
    return _login_page()


@router.post("/login")
def login(request: Request, password: str = Form("")) -> Response:
    if not auth.login_limiter.allow(auth.client_ip(request)):
        return _login_page("Too many attempts. Wait a minute and try again.", status_code=429)
    if not config.WMV_LOGIN_HASH:
        return _login_page("Login is disabled on this server.", status_code=503)
    if not auth.verify_password(password):
        return _login_page("Wrong password.", status_code=401)
    response = RedirectResponse("/wmv/", status_code=303)
    response.set_cookie(
        auth.SESSION_COOKIE,
        auth.make_session_token(),
        max_age=config.WMV_SESSION_MAX_AGE,
        httponly=True,
        secure=config.WMV_COOKIE_SECURE,
        samesite="lax",
        path="/wmv",
    )
    return _secure(response)


@router.post("/logout")
def logout() -> Response:
    response = RedirectResponse("/wmv/login", status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE, path="/wmv")
    return response


# ── API (session or bearer) ──

api = APIRouter(prefix="/api", dependencies=[Depends(auth.require_auth)])


@api.get("/graph")
def api_graph(
    types: str | None = Query(None, description="Comma-separated node types"),
    include_killed: bool = Query(False),
    db: WMVDB = Depends(get_db),
) -> dict:
    wanted = [t.strip() for t in types.split(",") if t.strip()] if types else None
    if wanted:
        unknown = [t for t in wanted if t not in NODE_TYPES]
        if unknown:
            raise HTTPException(400, f"Unknown node types {unknown}; expected any of {list(NODE_TYPES)}")
    graph = db.graph(types=wanted, include_killed=include_killed)
    categories.annotate(db, graph["nodes"])
    ideas_store.annotate_graph(db, graph["nodes"])
    return graph


@api.get("/nodes/{node_id}")
def api_node(node_id: int, db: WMVDB = Depends(get_db)) -> dict:
    hood = db.neighbourhood(node_id, hops=2)
    if hood is None:
        raise HTTPException(404, f"Node {node_id} not found")
    categories.annotate(db, [hood["node"], *hood["neighbours"]])
    ideas_store.annotate_graph(db, [hood["node"], *hood["neighbours"]])
    outputs = ideas_store.node_outputs(db, node_id)
    hood["outputs"] = outputs
    hood["page_links"] = ideas_store.page_links(db, node_id, outputs)
    return hood


@api.get("/categories")
def api_categories(db: WMVDB = Depends(get_db)) -> dict:
    return categories.summary(db)


@api.get("/stats")
def api_stats(db: WMVDB = Depends(get_db)) -> dict:
    return db.stats()


@api.get("/review-queue")
def api_review_queue(
    status: str = Query("pending"), limit: int = Query(200, ge=1, le=1000), db: WMVDB = Depends(get_db)
) -> list[dict]:
    return db.review_queue(status=status, limit=limit)


router.include_router(api)

from .ideas_routes import router as ideas_router; router.include_router(ideas_router)  # noqa: E402,E702 (P4 ideas)
from .cleanup_routes import router as cleanup_router; router.include_router(cleanup_router)  # noqa: E402,E702 (clean-up)
from .relay_routes import router as relay_router; router.include_router(relay_router)  # noqa: E402,E702 (Mac relay)
