"""Login (bcrypt + signed session cookie) and bearer-token auth for /wmv.

Fail closed: no WMV_LOGIN_HASH → every login is refused; no WMV_API_TOKEN → bearer refused.
Works over plain http when WMV_COOKIE_SECURE=false (no domain/HTTPS assumed).
"""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from collections import defaultdict, deque

import bcrypt
from fastapi import HTTPException, Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from . import config

SESSION_COOKIE = "wmv_session"
_SESSION_SALT = "wmv-session-v1"
_fallback_secret = secrets.token_urlsafe(32)


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(config.WMV_SESSION_SECRET or _fallback_secret, salt=_SESSION_SALT)


def verify_password(password: str) -> bool:
    stored = config.WMV_LOGIN_HASH
    if not stored or not password:
        return False
    try:
        return bcrypt.checkpw(password.encode("utf-8"), stored.encode("utf-8"))
    except ValueError:
        return False  # malformed hash in env → refuse rather than crash


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def make_session_token() -> str:
    return _serializer().dumps({"u": "wmv", "n": secrets.token_hex(8)})


def valid_session(token: str | None) -> bool:
    if not token:
        return False
    try:
        data = _serializer().loads(token, max_age=config.WMV_SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return False
    return isinstance(data, dict) and data.get("u") == "wmv"


def valid_bearer(header: str | None) -> bool:
    expected = config.WMV_API_TOKEN
    if not expected or not header:
        return False
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return False
    return hmac.compare_digest(token.strip().encode(), expected.encode())


def is_authenticated(request: Request) -> bool:
    if config.WMV_AUTH_DISABLED:  # open access, explicitly switched on per deployment
        return True
    return valid_bearer(request.headers.get("authorization")) or valid_session(
        request.cookies.get(SESSION_COOKIE)
    )


def require_auth(request: Request) -> None:
    """FastAPI dependency for /wmv/api/*: a session cookie or a bearer token."""
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="Login or bearer token required",
                            headers={"WWW-Authenticate": "Bearer"})


class RateLimiter:
    """In-memory sliding window: `limit` attempts per `window` seconds per key."""

    def __init__(self, limit: int, window: float):
        self.limit = limit
        self.window = window
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            hits = self._hits[key]
            while hits and now - hits[0] >= self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


login_limiter = RateLimiter(config.LOGIN_RATE_LIMIT, config.LOGIN_RATE_WINDOW_SECONDS)


def client_ip(request: Request) -> str:
    """The real client IP for rate limiting.

    Behind nginx, uvicorn's --proxy-headers already rewrites request.client from X-Forwarded-For.
    If it didn't (flag missing), the peer is the proxy itself: then take the right-most
    X-Forwarded-For hop, the one nginx appended, which the client cannot spoof.
    """
    peer = request.client.host if request.client else "unknown"
    if peer in config.WMV_TRUSTED_PROXIES:
        hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
        if hops:
            return hops[-1]
        real = request.headers.get("x-real-ip", "").strip()
        if real:
            return real
    return peer
