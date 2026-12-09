"""/wmv copier + script studio routes on the real app, with auth, mocked providers and a synchronous queue."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import config, jobs
from reels_kg.wmv.db import WMVDB

from .content_helpers import mock_providers  # noqa: F401

BEARER = {"Authorization": "Bearer test-token-123"}


@pytest.fixture
def client(wmv_config, mock_providers, monkeypatch):
    monkeypatch.setattr(config, "WMV_WORKER", False)
    with TestClient(app, base_url="http://testserver") as c:
        yield c


@pytest.fixture
def session(client):
    res = client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False)
    assert res.status_code == 303
    return client


def drain() -> list[dict]:
    db = WMVDB(config.WMV_DB_PATH)
    try:
        return jobs.drain(db)
    finally:
        db.close()


def make_script(client, brief="the group chat that never decides") -> int:
    res = client.post("/wmv/api/scripts/generate", json={"brief": brief}, headers=BEARER)
    assert res.status_code == 202
    drain()
    return res.json()["script_id"]


# ── auth ──

@pytest.mark.parametrize("method,path", [
    ("post", "/wmv/api/ingest/reel"), ("post", "/wmv/api/ingest/profile"), ("get", "/wmv/api/jobs/1"),
    ("get", "/wmv/api/refs"), ("get", "/wmv/api/refs/1"), ("post", "/wmv/api/scripts/generate"),
    ("get", "/wmv/api/scripts"), ("get", "/wmv/api/scripts/1"), ("post", "/wmv/api/scripts/1/review"),
    ("get", "/wmv/api/scripts/1/export"), ("get", "/wmv/api/styles"), ("get", "/wmv/api/exports"),
])
def test_api_requires_auth(client, method, path):
    assert getattr(client, method)(path).status_code == 401


def test_wrong_bearer_is_401(client):
    assert client.get("/wmv/api/styles", headers={"Authorization": "Bearer nope"}).status_code == 401


@pytest.mark.parametrize("page", ["/wmv/copy", "/wmv/scripts", "/wmv/library"])
def test_pages_redirect_to_login_without_session(client, page):
    res = client.get(page, follow_redirects=False)
    assert res.status_code == 303 and res.headers["location"] == "/wmv/login"


@pytest.mark.parametrize("page,marker", [("/wmv/copy", "WMV Copy"), ("/wmv/scripts", "WMV Scripts"),
                                         ("/wmv/library", "WMV Library")])
def test_pages_render_with_session(session, page, marker, monkeypatch):
    from reels_kg.wmv import ideas_routes
    monkeypatch.setattr(ideas_routes, "IDEAS_V2", False)  # with the flag on, copy and scripts redirect into Ideas
    res = session.get(page)
    assert res.status_code == 200 and marker in res.text and 'src="nav.js"' in res.text
    assert res.headers["x-frame-options"] == "DENY"


def test_pages_use_relative_urls_only(session):
    for page in ("/wmv/copy", "/wmv/scripts", "/wmv/library"):
        text = session.get(page).text
        assert "fetch('/" not in text and "https://" not in text.replace("https?:", "")


def test_nav_js_and_mindmap_include(session):
    js = session.get("/wmv/nav.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"] and "Library" in js.text
    assert '<script src="nav.js"></script>' in session.get("/wmv/").text


# ── the copy flow over the API ──

def test_reel_flow_ingest_job_script_review_export(session):
    res = session.post("/wmv/api/ingest/reel", json={"url": "https://www.instagram.com/reel/FLOW1/", "city": "dubai"})
    assert res.status_code == 202
    body = res.json()
    job = session.get(f"/wmv/api/jobs/{body['job_id']}").json()
    assert job["status"] == "queued" and job["kind"] == "blueprint"
    done = drain()
    assert [j["status"] for j in done] == ["done", "done"]
    bp_job = session.get(f"/wmv/api/jobs/{body['job_id']}").json()
    script_id = bp_job["result"]["script_id"]

    ref = session.get(f"/wmv/api/refs/{body['ref_id']}").json()
    assert ref["status"] == "blueprinted" and ref["blueprint"]["beats"] and ref["scripts"][0]["id"] == script_id
    assert session.get("/wmv/api/refs").json()[0]["has_blueprint"]

    script = session.get(f"/wmv/api/scripts/{script_id}").json()
    assert script["status"] == "in_review" and script["guardrail_report"]["passed"] and script["latest_job"]["status"] == "done"
    assert session.get(f"/wmv/api/scripts/{script_id}/export").status_code == 409

    approved = session.post(f"/wmv/api/scripts/{script_id}/review", json={"action": "approve", "hook_pick": "c", "notes": "good"})
    assert approved.json()["status"] == "approved"
    export = session.get(f"/wmv/api/scripts/{script_id}/export")
    assert export.status_code == 200 and export.json()["entry"]["_hook_pick"] == "c"
    assert list(session.get("/wmv/api/exports").json()) == [export.json()["key"]]
    assert [s["status"] for s in session.get("/wmv/api/scripts?status=approved").json()] == ["approved"]


def test_ingest_reel_rejects_unsupported_url(session):
    res = session.post("/wmv/api/ingest/reel", json={"url": "https://youtube.com/watch?v=abc"})
    assert res.status_code == 400


def test_ingest_reel_validates_body(session):
    assert session.post("/wmv/api/ingest/reel", json={"url": "x"}).status_code == 422
    assert session.post("/wmv/api/ingest/reel", json={"url": "https://www.instagram.com/reel/A/", "city": "paris"}).status_code == 422


def test_cap_reached_is_429(session, monkeypatch):
    monkeypatch.setattr(config, "WMV_DAILY_USD_CAP", 0.0)
    assert session.post("/wmv/api/ingest/reel", json={"url": "https://www.instagram.com/reel/CAP/"}).status_code == 429
    assert session.post("/wmv/api/ingest/profile", json={"handle": "@someone"}).status_code == 429
    assert session.post("/wmv/api/scripts/generate", json={"brief": "x"}).status_code == 429


def test_profile_ingest_over_bearer(client):
    res = client.post("/wmv/api/ingest/profile", json={"handle": "@mock_creator", "limit": 2}, headers=BEARER)
    assert res.status_code == 202 and res.json()["username"] == "mock_creator"
    done = drain()
    assert done[0]["kind"] == "profile" and len(done[0]["result"]["kept"]) == 2
    assert len(client.get("/wmv/api/refs?status=blueprinted", headers=BEARER).json()) == 2


def test_profile_ingest_rejects_post_url(client):
    res = client.post("/wmv/api/ingest/profile", json={"handle": "https://www.instagram.com/reel/A/"}, headers=BEARER)
    assert res.status_code == 400


def test_missing_things_are_404(client):
    for path in ("/wmv/api/jobs/999", "/wmv/api/refs/999", "/wmv/api/scripts/999", "/wmv/api/scripts/999/export"):
        assert client.get(path, headers=BEARER).status_code == 404, path
    assert client.post("/wmv/api/scripts/999/review", json={"action": "approve"}, headers=BEARER).status_code == 404


# ── generate + review ──

@pytest.mark.parametrize("body", [{}, {"brief": "x", "idea_id": 1}])
def test_generate_needs_exactly_one_source(client, body):
    assert client.post("/wmv/api/scripts/generate", json=body, headers=BEARER).status_code == 400


def test_generate_ref_without_blueprint_is_409(client):
    ref = client.post("/wmv/api/ingest/reel", json={"url": "https://www.instagram.com/reel/NOBP/", "auto_script": False},
                      headers=BEARER).json()
    res = client.post("/wmv/api/scripts/generate", json={"ref_id": ref["ref_id"]}, headers=BEARER)
    assert res.status_code == 409


def test_generate_unknown_idea_is_404(client):
    assert client.post("/wmv/api/scripts/generate", json={"idea_id": 4242}, headers=BEARER).status_code == 404


def test_generate_from_idea_and_reject_writes_feedback_and_edges(client):
    db = WMVDB(config.WMV_DB_PATH)
    try:
        jobs.store.ensure_schema(db)
        idea = db.upsert_node("idea", "Sunday is not dead", body="pitch")
    finally:
        db.close()
    res = client.post("/wmv/api/scripts/generate", json={"idea_id": idea, "city": "bangalore"}, headers=BEARER)
    script_id = res.json()["script_id"]
    drain()
    rej = client.post(f"/wmv/api/scripts/{script_id}/review", json={"action": "reject", "reason_tag": "too-stat-led"},
                      headers=BEARER)
    assert rej.json()["status"] == "rejected"
    db = WMVDB(config.WMV_DB_PATH)
    try:
        fb = {(r["target_kind"], r["action"], r["source"]) for r in db.conn.execute("SELECT * FROM feedback")}
        assert ("script", "reject", "kronus") in fb and ("node", "rejected", "kronus") in fb
        node_id = db.conn.execute("SELECT node_id FROM scripts WHERE id=?", (script_id,)).fetchone()[0]
        edge = db.conn.execute("SELECT type FROM edges WHERE src=? AND dst=? AND type='rejected'", (node_id, idea)).fetchone()
        assert edge is not None and db.get_node(node_id)["status"] == "rejected"
    finally:
        db.close()


def test_approve_writes_picked_edges_and_hook_node(session):
    script_id = make_script(session)
    session.post(f"/wmv/api/scripts/{script_id}/review", json={"action": "approve", "hook_pick": "b"})
    db = WMVDB(config.WMV_DB_PATH)
    try:
        node_id = db.conn.execute("SELECT node_id FROM scripts WHERE id=?", (script_id,)).fetchone()[0]
        picked = db.conn.execute("SELECT n.type, n.status FROM edges e JOIN nodes n ON n.id=e.dst "
                                 "WHERE e.src=? AND e.type='picked'", (node_id,)).fetchall()
        assert ("hook", "saved") in {(r[0], r[1]) for r in picked}
        assert db.conn.execute("SELECT COUNT(*) FROM feedback WHERE target_kind='script' AND action='approve'").fetchone()[0] == 1
    finally:
        db.close()


def test_regenerate_queues_a_new_version(session):
    script_id = make_script(session)
    res = session.post(f"/wmv/api/scripts/{script_id}/review", json={"action": "regenerate", "notes": "funnier"})
    assert res.json()["status"] == "drafted" and res.json()["job_id"]
    drain()
    script = session.get(f"/wmv/api/scripts/{script_id}").json()
    assert len(script["versions"]) == 2 and script["status"] == "in_review"


def test_review_validation(session):
    script_id = make_script(session)
    assert session.post(f"/wmv/api/scripts/{script_id}/review", json={"action": "ship"}).status_code == 422
    assert session.post(f"/wmv/api/scripts/{script_id}/review", json={"action": "approve", "hook_pick": "d"}).status_code == 422


def test_review_of_undrafted_script_is_400(session):
    res = session.post("/wmv/api/scripts/generate", json={"brief": "x"})
    assert session.post(f"/wmv/api/scripts/{res.json()['script_id']}/review", json={"action": "approve"}).status_code == 400


def test_styles_endpoint(client):
    styles = client.get("/wmv/api/styles", headers=BEARER).json()
    assert len(styles) == 17 and styles[0]["examples"]


# ── thumbnails ──

def test_thumbnail_auth_name_and_file(session, client):
    thumbs = config.WMV_MEDIA_DIR / "thumbs"
    thumbs.mkdir(parents=True, exist_ok=True)
    (thumbs / "ABC.jpg").write_bytes(b"\xff\xd8jpeg")
    assert session.get("/wmv/media/thumbs/ABC.jpg").content == b"\xff\xd8jpeg"
    assert session.get("/wmv/media/thumbs/missing.jpg").status_code == 404
    assert session.get("/wmv/media/thumbs/..%2Fsecret.jpg").status_code == 404
    session.cookies.clear()
    assert session.get("/wmv/media/thumbs/ABC.jpg").status_code == 401


def test_old_wmv_routes_still_work(client):
    assert client.get("/wmv/api/stats", headers=BEARER).status_code == 200
    assert client.get("/wmv/login").status_code == 200


def test_lifespan_starts_worker_when_enabled(wmv_config, mock_providers, monkeypatch):
    monkeypatch.setattr(config, "WMV_WORKER", True)
    with TestClient(app):
        assert jobs._worker is not None and jobs._worker.is_alive()
        worker = jobs._worker
    assert jobs._worker is None and not worker.is_alive()
