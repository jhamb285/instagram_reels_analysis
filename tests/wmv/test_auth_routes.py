"""Login, session, bearer and rate limit on the real app (reels-kg app with /wmv mounted)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import auth, config
from reels_kg.wmv.auth import RateLimiter
from reels_kg.wmv.db import WMVDB

BEARER = {"Authorization": "Bearer test-token-123"}


@pytest.fixture
def client(wmv_config):
    with TestClient(app, base_url="http://testserver") as c:
        yield c


def _login(client, password="correct horse"):
    return client.post("/wmv/login", data={"password": password}, follow_redirects=False)


def test_login_page_renders(client):
    assert "Sign in" in client.get("/wmv/login").text


def test_login_fails_closed_without_hash(client, monkeypatch):
    monkeypatch.setattr(config, "WMV_LOGIN_HASH", "")
    assert _login(client).status_code == 503


def test_verify_password_false_without_hash(monkeypatch):
    monkeypatch.setattr(config, "WMV_LOGIN_HASH", "")
    assert auth.verify_password("anything") is False


def test_verify_password_false_on_malformed_hash(monkeypatch):
    monkeypatch.setattr(config, "WMV_LOGIN_HASH", "not-a-bcrypt-hash")
    assert auth.verify_password("anything") is False


def test_bad_password_is_401(client):
    assert _login(client, "wrong").status_code == 401


def test_good_password_sets_session_cookie(client):
    res = _login(client)
    cookie = res.headers["set-cookie"].lower()
    assert res.status_code == 303 and "httponly" in cookie and "samesite=lax" in cookie


def test_cookie_secure_flag_follows_config(client, monkeypatch):
    monkeypatch.setattr(config, "WMV_COOKIE_SECURE", True)
    assert "secure" in _login(client).headers["set-cookie"].lower()


def test_cookie_not_secure_when_disabled(client):
    assert "secure" not in _login(client).headers["set-cookie"].lower()


def test_rate_limit_after_five_attempts(client):
    codes = [_login(client, "wrong").status_code for _ in range(6)]
    assert codes[:5] == [401] * 5 and codes[5] == 429


def test_rate_limit_blocks_even_correct_password(client):
    for _ in range(5):
        _login(client, "wrong")
    assert _login(client).status_code == 429


def test_rate_limiter_window_expires():
    limiter = RateLimiter(2, 60)
    assert limiter.allow("ip", now=0) and limiter.allow("ip", now=1)
    assert not limiter.allow("ip", now=2)
    assert limiter.allow("ip", now=61)


def test_mindmap_redirects_to_login_without_session(client):
    res = client.get("/wmv/", follow_redirects=False)
    assert res.status_code == 303 and res.headers["location"] == "/wmv/login"


def test_mindmap_served_after_login(client):
    _login(client)
    res = client.get("/wmv/")
    assert res.status_code == 200 and "WMV Galaxy" in res.text and res.headers["x-frame-options"] == "DENY"


def test_wmv_without_slash_redirects(client):
    assert client.get("/wmv", follow_redirects=False).status_code == 307


def test_api_requires_auth(client):
    assert client.get("/wmv/api/stats").status_code == 401


def test_api_accepts_bearer(client):
    assert client.get("/wmv/api/stats", headers=BEARER).status_code == 200


def test_api_rejects_wrong_bearer(client):
    assert client.get("/wmv/api/stats", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_api_rejects_bearer_when_token_unset(client, monkeypatch):
    monkeypatch.setattr(config, "WMV_API_TOKEN", "")
    assert client.get("/wmv/api/stats", headers={"Authorization": "Bearer "}).status_code == 401


def test_api_accepts_session(client):
    _login(client)
    assert client.get("/wmv/api/graph").status_code == 200


def test_tampered_session_rejected(client):
    client.cookies.set(auth.SESSION_COOKIE, "forged.value", path="/wmv")
    assert client.get("/wmv/api/stats").status_code == 401


def test_logout_clears_cookie(client):
    _login(client)
    res = client.post("/wmv/logout", follow_redirects=False)
    assert res.status_code == 303 and auth.SESSION_COOKIE in res.headers["set-cookie"]


def _seed(path):
    db = WMVDB(path)
    db.migrate()
    a = db.upsert_node("pillar", "FOMO")
    b = db.upsert_node("hook", "Your friends went out", status="killed")
    c = db.upsert_node("persona", "Larry")
    db.upsert_edge(b, a, "exemplifies")
    db.upsert_edge(a, c, "targets_persona")
    db.queue_for_review("x", "y", "references", 0.3, "ev", "f")
    db.close()
    return a


def test_graph_hides_killed_by_default(client):
    _seed(config.WMV_DB_PATH)
    body = client.get("/wmv/api/graph", headers=BEARER).json()
    assert {n["title"] for n in body["nodes"]} == {"FOMO", "Larry"} and len(body["links"]) == 1


def test_graph_include_killed(client):
    _seed(config.WMV_DB_PATH)
    body = client.get("/wmv/api/graph?include_killed=true", headers=BEARER).json()
    assert len(body["nodes"]) == 3


def test_graph_type_filter(client):
    _seed(config.WMV_DB_PATH)
    body = client.get("/wmv/api/graph?types=persona", headers=BEARER).json()
    assert [n["type"] for n in body["nodes"]] == ["persona"]


def test_graph_unknown_type_is_400(client):
    assert client.get("/wmv/api/graph?types=banana", headers=BEARER).status_code == 400


def test_node_detail_has_two_hop_neighbours(client):
    node_id = _seed(config.WMV_DB_PATH)
    body = client.get(f"/wmv/api/nodes/{node_id}", headers=BEARER).json()
    assert body["node"]["title"] == "FOMO" and len(body["neighbours"]) == 2


def test_node_detail_404(client):
    assert client.get("/wmv/api/nodes/4242", headers=BEARER).status_code == 404


def test_review_queue_lists_pending(client):
    _seed(config.WMV_DB_PATH)
    assert len(client.get("/wmv/api/review-queue", headers=BEARER).json()) == 1


def test_existing_reels_routes_untouched(client):
    paths = {getattr(r, "path", None) for r in app.routes}
    assert {"/", "/analytics", "/api/stats", "/api/graph", "/api/reels"} <= paths
