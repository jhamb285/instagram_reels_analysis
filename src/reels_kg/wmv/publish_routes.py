"""/wmv routes for posting library items to Instagram and managing their ad budgets (publish.py).

Reading the state follows the site's normal auth. Everything that posts or touches money needs a real
login (session cookie or bearer token) even when WMV_AUTH_DISABLED opens the rest of the site, unless
WMV_PUBLISH_OPEN says otherwise.
"""
from __future__ import annotations

from typing import Iterator, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from . import auth, config, library, publish
from .db import WMVDB
from .routes import _secure

router = APIRouter(prefix="/wmv", tags=["wmv-publish"])


def get_db() -> Iterator[WMVDB]:
    db = WMVDB(config.WMV_DB_PATH)
    try:
        publish.ensure_schema(db)
        yield db
    finally:
        db.close()


def may_publish(request: Request) -> bool:
    if config.WMV_PUBLISH_OPEN:
        return auth.is_authenticated(request)
    return auth.valid_bearer(request.headers.get("authorization")) or auth.valid_session(
        request.cookies.get(auth.SESSION_COOKIE))


def require_publish(request: Request) -> None:
    if not may_publish(request):
        raise HTTPException(status_code=401, detail="Enter the WMV password to post or change budgets.")


def _run(action):  # noqa: ANN001, ANN202 - turns a PublishError into a 400 with its message
    try:
        return action()
    except publish.PublishError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None


# ── Static + media ──

@router.get("/publish", response_class=HTMLResponse)
def publish_page(request: Request) -> Response:
    """The Post & Ads page. Opening it follows the site's auth; posting and budgets still ask for the password."""
    if not auth.is_authenticated(request):
        return RedirectResponse("/wmv/login", status_code=303)
    return _secure(HTMLResponse((config.STATIC_DIR / "publish.html").read_text(encoding="utf-8")))


@router.get("/publish.js", include_in_schema=False)
def publish_js() -> Response:
    body = (config.STATIC_DIR / "publish.js").read_text(encoding="utf-8")
    return Response(body, media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@router.get("/media/pub/{expires}/{signature}/{carousel_id}/{city}/{style}/{name}", include_in_schema=False)
def signed_slide(expires: int, signature: str, carousel_id: str, city: str, style: str, name: str) -> Response:
    """A carousel slide for Meta's servers: no login, but only with a fresh signature from publish.py."""
    if not publish.valid_media_signature(expires, signature, carousel_id, city, style, name):
        raise HTTPException(status_code=404)
    path = library.carousel_image_path(carousel_id, city, style, name)
    if path is None:
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type=library.CAROUSEL_MEDIA_TYPES[path.suffix])


# ── State (site auth) ──

state_api = APIRouter(prefix="/api/publish", dependencies=[Depends(auth.require_auth)])


@state_api.get("/state")
def state(request: Request, db: WMVDB = Depends(get_db)) -> dict:
    return {
        "configured": publish.configured(), "ads_configured": publish.ads_configured(),
        "unlocked": may_publish(request), "login_enabled": bool(config.WMV_LOGIN_HASH),
        "audiences": publish.audience_list(),
        "limits": {"min_daily_inr": config.WMV_BOOST_MIN_DAILY_INR, "max_daily_inr": config.WMV_BOOST_MAX_DAILY_INR,
                   "max_days": config.WMV_BOOST_MAX_DAYS, "caption_chars": publish.CAPTION_MAX_CHARS},
        "posts": publish.posts_by_item(db),
    }


class LoginIn(BaseModel):
    password: str = Field("", max_length=200)


@state_api.post("/login")
def login(body: LoginIn, request: Request) -> Response:
    if not auth.login_limiter.allow(auth.client_ip(request)):
        raise HTTPException(status_code=429, detail="Too many attempts. Wait a minute and try again.")
    if not config.WMV_LOGIN_HASH:
        raise HTTPException(status_code=503, detail="Login is disabled on this server.")
    if not auth.verify_password(body.password):
        raise HTTPException(status_code=401, detail="Wrong password.")
    response = JSONResponse({"unlocked": True})
    response.set_cookie(auth.SESSION_COOKIE, auth.make_session_token(), max_age=config.WMV_SESSION_MAX_AGE,
                        httponly=True, secure=config.WMV_COOKIE_SECURE, samesite="lax", path="/wmv")
    return _secure(response)


# ── Posting and budgets (real login) ──

api = APIRouter(prefix="/api/publish", dependencies=[Depends(require_publish)])


class PostIn(BaseModel):
    kind: Literal["video", "carousel"]
    key: str = Field(..., min_length=1, max_length=200)
    caption: str = Field(..., max_length=4000)
    title: str = Field("", max_length=200)
    city: str = Field("", max_length=40)
    style: str = Field("", max_length=60)
    hook: str = Field("", max_length=2)
    again: bool = False
    trial: Literal["", "manual", "auto"] = ""


@api.post("/posts")
def create_post(body: PostIn, db: WMVDB = Depends(get_db)) -> dict:
    return _run(lambda: publish.start_post(db, body.kind, body.key, body.caption, title=body.title, city=body.city,
                                           style=body.style, hook=body.hook, again=body.again,
                                           trial=body.trial))


@api.get("/posts")
def list_posts(db: WMVDB = Depends(get_db)) -> dict:
    return {"posts": _run(lambda: publish.list_posts(db))}


@api.get("/posts/{post_id}")
def read_post(post_id: int, db: WMVDB = Depends(get_db)) -> dict:
    post = publish.get_post(db, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="No such post")
    return post


@api.get("/campaigns")
def list_campaigns(db: WMVDB = Depends(get_db)) -> dict:
    return {"campaigns": _run(lambda: publish.campaigns(db))}


class BoostIn(BaseModel):
    ig_media_id: str = Field(..., pattern=r"^\d{5,25}$")
    audience: str = Field(..., max_length=60)
    daily_inr: int = Field(..., ge=1, le=100000)
    days: int = Field(..., ge=1, le=365)
    post_id: int | None = None
    title: str = Field("", max_length=200)
    start_at: str = Field("", max_length=40)
    activate: bool = False


@api.post("/boosts")
def create_boost(body: BoostIn, db: WMVDB = Depends(get_db)) -> dict:
    return _run(lambda: publish.create_boost(db, body.ig_media_id, body.audience, body.daily_inr, body.days,
                                             post_id=body.post_id, title=body.title,
                                             start_at=body.start_at or None, activate=body.activate))


class CampaignStatusIn(BaseModel):
    active: bool


@api.post("/campaigns/{campaign_id}/status")
def campaign_status(campaign_id: str, body: CampaignStatusIn) -> dict:
    return _run(lambda: publish.set_campaign_active(campaign_id, body.active))


class AdsetIn(BaseModel):
    daily_inr: int | None = Field(None, ge=1, le=100000)
    end_in_days: int | None = Field(None, ge=1, le=365)
    start_at: str = Field("", max_length=40)


@api.patch("/adsets/{adset_id}")
def adset_update(adset_id: str, body: AdsetIn, db: WMVDB = Depends(get_db)) -> dict:
    return _run(lambda: publish.update_adset(adset_id, daily_inr=body.daily_inr, end_in_days=body.end_in_days,
                                             start_at=body.start_at or None, db=db))


router.include_router(state_api)
router.include_router(api)
