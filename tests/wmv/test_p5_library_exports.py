"""P5: animation library media (auth, traversal guard, byte ranges), library API, export bundle, mark-exported,
the forwarded client IP for the login rate limit, and pull-approved.mjs against the bundle."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from reels_kg.web.app import app
from reels_kg.wmv import auth, config, export, jobs, library, store
from reels_kg.wmv.db import WMVDB
from reels_kg.wmv.styles import catalogue_json

from .content_helpers import mock_providers  # noqa: F401

BEARER = {"Authorization": "Bearer test-token-123"}
VIDEO_BYTES = bytes(range(256)) * 40  # 10 240 bytes, every offset distinct enough to check slices
HF_ROOT = Path("~/Desktop/WMV-AJ/AI_Video/wmv-hyperframes").expanduser()
PULL_SCRIPT = HF_ROOT / "scripts" / "pull-approved.mjs"
VO_SCRIPTS = HF_ROOT / "videos" / "_series" / "vo-scripts.json"


@pytest.fixture
def libdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    lib = tmp_path / "library"
    lib.mkdir()
    for style in catalogue_json():
        for example in style["examples"]:
            (lib / example["file"]).write_bytes(VIDEO_BYTES)
    (tmp_path / "secret.mp4").write_bytes(b"outside the library")
    monkeypatch.setattr(config, "WMV_LIBRARY_DIR", lib)
    monkeypatch.setattr(config, "WMV_MEDIA_DIR", tmp_path / "media")
    return lib


@pytest.fixture
def client(wmv_config, mock_providers, libdir, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "WMV_WORKER", False)
    with TestClient(app, base_url="http://testserver") as c:
        yield c


@pytest.fixture
def session(client):
    assert client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False).status_code == 303
    return client


def _drain() -> None:
    db = WMVDB(config.WMV_DB_PATH)
    try:
        jobs.drain(db)
    finally:
        db.close()


def _script(client, brief: str, approve: bool = True) -> int:
    res = client.post("/wmv/api/scripts/generate", json={"brief": brief}, headers=BEARER)
    assert res.status_code == 202
    _drain()
    script_id = res.json()["script_id"]
    if approve:
        assert client.post(f"/wmv/api/scripts/{script_id}/review", json={"action": "approve"},
                           headers=BEARER).json()["status"] == "approved"
    return script_id


def _first_file() -> str:
    return catalogue_json()[0]["examples"][0]["file"]


# ── library media ──

def test_library_video_requires_auth(client):
    assert client.get(f"/wmv/media/library/{_first_file()}").status_code == 401


def test_library_video_served_with_session(session):
    res = session.get(f"/wmv/media/library/{_first_file()}")
    assert res.status_code == 200 and res.content == VIDEO_BYTES and res.headers["content-type"] == "video/mp4"
    assert res.headers.get("accept-ranges") == "bytes"


def test_library_video_served_with_bearer(client):
    assert client.get(f"/wmv/media/library/{_first_file()}", headers=BEARER).status_code == 200


def test_library_video_range_request_returns_206_slice(session):
    res = session.get(f"/wmv/media/library/{_first_file()}", headers={"Range": "bytes=100-299"})
    assert res.status_code == 206
    assert res.content == VIDEO_BYTES[100:300]
    assert res.headers["content-range"] == f"bytes 100-299/{len(VIDEO_BYTES)}"


def test_library_video_open_ended_range(session):
    res = session.get(f"/wmv/media/library/{_first_file()}", headers={"Range": "bytes=10000-"})
    assert res.status_code == 206 and res.content == VIDEO_BYTES[10000:]


@pytest.mark.parametrize("name", [
    "..%2Fsecret.mp4", "%2E%2E%2Fsecret.mp4", "..secret.mp4", "a..mp4", ".hidden.mp4", "secret.txt",
    "%2Fetc%2Fpasswd", "WMV_nope.mp4",
])
def test_library_video_traversal_and_unknown_names_are_404(session, name):
    assert session.get(f"/wmv/media/library/{name}").status_code == 404


def test_library_video_path_traversal_segments_never_reach_outside(session):
    res = session.get("/wmv/media/library/../secret.mp4")
    assert res.status_code == 404 and b"outside the library" not in res.content


def test_video_path_rejects_symlink_escaping_library(libdir):
    (libdir / "link.mp4").symlink_to(libdir.parent / "secret.mp4")
    assert library.video_path("link.mp4") is None
    assert library.video_path(_first_file()) == (libdir / _first_file()).resolve()


def test_poster_route_404_for_bad_names(session):
    assert session.get("/wmv/media/library-posters/..%2Fx.jpg").status_code == 404
    assert session.get("/wmv/media/library-posters/missing.jpg").status_code == 404


def test_poster_route_requires_auth(client):
    assert client.get("/wmv/media/library-posters/x.jpg").status_code == 401


# ── library API ──

def test_library_api_lists_styles_videos_and_scripts(session):
    script_id = _script(session, "the group chat that never decides", approve=False)
    style_id = session.get(f"/wmv/api/scripts/{script_id}").json()["style_id"]
    data = session.get("/wmv/api/library").json()
    assert len(data["styles"]) == 17 and data["files"]["missing"] == [] and data["files"]["dir_ok"]
    first = data["styles"][0]["examples"][0]
    assert first["exists"] and first["url"] == f"media/library/{first['file']}"
    by_id = {s["id"]: s for s in data["styles"]}
    assert [x["id"] for x in by_id[style_id]["scripts"]] == [script_id]
    assert all(s["mood_tags"] and s["beat_affinities"] for s in data["styles"])


def test_library_api_reports_missing_files(session, libdir):
    gone = _first_file()
    (libdir / gone).unlink()
    data = session.get("/wmv/api/library").json()
    assert data["files"]["missing"] == [gone]
    example = data["styles"][0]["examples"][0]
    assert example["exists"] is False and example["url"] is None


def test_library_api_requires_auth(client):
    assert client.get("/wmv/api/library").status_code == 401


def test_styles_yaml_files_all_present_in_real_library_dir():
    real = Path("~/Desktop/WMV-AJ/AI_Video/wmv-hyperframes/videos/renders/vox2/slim").expanduser()
    if not real.is_dir():
        pytest.skip("real library dir not on this machine")
    listed = {e["file"] for s in catalogue_json() for e in s["examples"]}
    assert sorted(f for f in listed if not (real / f).is_file()) == []



# ── library wall + views ──

def test_should_list_every_video_on_the_wall_full_video_first(session):
    data = session.get("/wmv/api/library/wall").json()
    first_concept = [v for v in data["videos"] if v["concept"] == data["concepts"][0]["id"]]
    assert len(data["videos"]) == len(library.catalog()["items"]) and first_concept[0]["kind"] == "full"


def test_should_save_and_return_my_views_for_a_video(session):
    file = _first_file()
    session.put("/wmv/api/library/notes", json={"file": file, "text": "  Hook is too slow  "})
    views = {v["file"]: v["views"] for v in session.get("/wmv/api/library/wall").json()["videos"]}
    assert views[file] == "Hook is too slow"


def test_should_drop_a_note_cleared_to_empty(session):
    file = _first_file()
    session.put("/wmv/api/library/notes", json={"file": file, "text": "first take"})
    session.put("/wmv/api/library/notes", json={"file": file, "text": ""})
    assert session.get("/wmv/api/library/notes", headers=BEARER).json()["notes"] == {}


def test_should_refuse_a_note_for_an_unknown_video(session):
    assert session.put("/wmv/api/library/notes", json={"file": "nope.mp4", "text": "x"}).status_code == 404


def test_should_require_auth_for_notes(client):
    assert client.put("/wmv/api/library/notes", json={"file": _first_file(), "text": "x"}).status_code == 401


def _first_hook() -> str:
    return library.hook_bank()["hooks"][0]["id"]


def test_should_list_the_hook_bank_on_the_wall_undecided(session):
    bank = session.get("/wmv/api/library/wall").json()["hook_bank"]
    assert len(bank["hooks"]) == len(library.hook_ids()) and all(h["pick"] == "" and h["views"] == "" for h in bank["hooks"])
    assert "_about" not in bank


def test_should_save_and_return_a_pick_for_a_hook(session):
    hook = _first_hook()
    assert session.put(f"/wmv/api/library/hooks/{hook}/pick", json={"pick": "pick"}).status_code == 200
    picks = {h["id"]: h["pick"] for h in session.get("/wmv/api/library/wall").json()["hook_bank"]["hooks"]}
    assert picks[hook] == "pick"


def test_should_clear_a_pick_set_to_empty(session):
    hook = _first_hook()
    session.put(f"/wmv/api/library/hooks/{hook}/pick", json={"pick": "maybe"})
    session.put(f"/wmv/api/library/hooks/{hook}/pick", json={"pick": ""})
    assert session.get("/wmv/api/library/notes", headers=BEARER).json()["notes"] == {}


def test_should_refuse_a_pick_outside_pick_maybe_no(session):
    assert session.put(f"/wmv/api/library/hooks/{_first_hook()}/pick", json={"pick": "love"}).status_code == 422


def test_should_404_a_pick_for_an_unknown_hook(session):
    assert session.put("/wmv/api/library/hooks/NOPE-1/pick", json={"pick": "pick"}).status_code == 404


def test_should_require_auth_for_hook_picks(client):
    assert client.put(f"/wmv/api/library/hooks/{_first_hook()}/pick", json={"pick": "pick"}).status_code == 401


def test_should_save_views_for_a_hook_through_the_notes_box(session):
    hook = _first_hook()
    assert session.put("/wmv/api/library/notes", json={"file": f"hook:{hook}", "text": " punchier "}).status_code == 200
    views = {h["id"]: h["views"] for h in session.get("/wmv/api/library/wall").json()["hook_bank"]["hooks"]}
    assert views[hook] == "punchier"


def test_should_refuse_a_note_for_an_unknown_hook(session):
    assert session.put("/wmv/api/library/notes", json={"file": "hook:NOPE-1", "text": "x"}).status_code == 404


def test_should_give_every_bank_hook_a_unique_id_and_the_fields_the_page_shows():
    hooks = library.hook_bank()["hooks"]
    assert len({h["id"] for h in hooks}) == len(hooks)
    fields = {"id", "city", "len", "when", "type", "emotion", "slab1", "slab2", "vo", "visual", "fact", "data"}
    assert [h["id"] for h in hooks if not fields <= h.keys()] == []


@pytest.mark.parametrize("length,limit", [("H8", 7), ("H10", 10), ("H19", 14)])
def test_should_keep_every_bank_voice_over_inside_its_word_limit(length, limit):
    over = [h["id"] for h in library.hook_bank()["hooks"] if h["len"] == length and len(h["vo"].split()) > limit]
    assert over == []


def test_should_keep_wall_catalogue_and_styles_yaml_in_step():
    # Every styles.yaml example is on the wall under the same style; the wall may also carry newer
    # videos (reels, footage pieces) that are not style examples.
    listed = {e["file"]: s["id"] for s in catalogue_json() for e in s["examples"]}
    on_wall = {i["file"]: i["style"] for i in library.catalog()["items"]}
    assert {f: on_wall.get(f) for f in listed} == listed

# ── export bundle + mark-exported ──

def test_bundle_returns_only_approved_not_exported(session):
    first = _script(session, "the group chat that never decides")
    second = _script(session, "brunch plans that die in the chat")
    _script(session, "a draft nobody approved", approve=False)
    session.post(f"/wmv/api/scripts/{first}/mark-exported")
    bundle = session.get("/wmv/api/exports?status=approved").json()
    assert len(bundle) == 1 and next(iter(bundle)).startswith(f"studio-{second}-")
    assert all(export.validate_entry(e) == [] for e in bundle.values())
    everything = session.get("/wmv/api/exports").json()  # default unchanged: approved + exported
    assert sorted(k.split("-")[1] for k in everything) == sorted([str(first), str(second)])


def test_bundle_rejects_unknown_status(session):
    assert session.get("/wmv/api/exports?status=drafted").status_code == 422


def test_bundle_empty_when_nothing_approved(session):
    assert session.get("/wmv/api/exports?status=approved").json() == {}


def test_mark_exported_moves_approved_to_exported(session):
    script_id = _script(session, "the group chat that never decides")
    res = session.post(f"/wmv/api/scripts/{script_id}/mark-exported", headers=BEARER)
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "exported" and body["already"] is False and body["key"].startswith(f"studio-{script_id}-")
    assert session.get(f"/wmv/api/scripts/{script_id}").json()["status"] == "exported"
    assert session.get(f"/wmv/api/scripts/{script_id}/export").status_code == 200  # still downloadable


def test_mark_exported_is_idempotent(session):
    script_id = _script(session, "the group chat that never decides")
    session.post(f"/wmv/api/scripts/{script_id}/mark-exported")
    again = session.post(f"/wmv/api/scripts/{script_id}/mark-exported")
    assert again.status_code == 200 and again.json()["already"] is True


def test_mark_exported_refuses_unapproved_script(session):
    script_id = _script(session, "a draft nobody approved", approve=False)
    res = session.post(f"/wmv/api/scripts/{script_id}/mark-exported")
    assert res.status_code == 409 and "approved" in res.json()["detail"]


def test_mark_exported_unknown_script_is_404(session):
    assert session.post("/wmv/api/scripts/9999/mark-exported").status_code == 404


def test_mark_exported_requires_auth(client):
    assert client.post("/wmv/api/scripts/1/mark-exported").status_code == 401


def test_mark_exported_records_feedback(session):
    script_id = _script(session, "the group chat that never decides")
    session.post(f"/wmv/api/scripts/{script_id}/mark-exported", headers=BEARER)
    db = WMVDB(config.WMV_DB_PATH)
    try:
        store.ensure_schema(db)
        row = db.conn.execute("SELECT source FROM feedback WHERE target_kind='script' AND target=? AND action='exported'",
                              (script_id,)).fetchone()
    finally:
        db.close()
    assert row["source"] == "kronus"


# ── forwarded client IP ──

def _request(peer: str, headers: dict[str, str]) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "client": (peer, 1234), "headers": raw, "method": "POST", "path": "/"})


def test_client_ip_uses_rightmost_forwarded_hop_from_trusted_proxy():
    req = _request("127.0.0.1", {"X-Forwarded-For": "6.6.6.6, 203.0.113.7"})
    assert auth.client_ip(req) == "203.0.113.7"


def test_client_ip_ignores_forwarded_header_from_untrusted_peer():
    assert auth.client_ip(_request("198.51.100.4", {"X-Forwarded-For": "1.2.3.4"})) == "198.51.100.4"


def test_client_ip_falls_back_to_x_real_ip_then_peer():
    assert auth.client_ip(_request("127.0.0.1", {"X-Real-IP": "203.0.113.9"})) == "203.0.113.9"
    assert auth.client_ip(_request("127.0.0.1", {})) == "127.0.0.1"


def test_login_rate_limit_is_per_forwarded_ip(client, monkeypatch):
    monkeypatch.setattr(config, "WMV_TRUSTED_PROXIES", ("testclient",))
    for _ in range(5):
        client.post("/wmv/login", data={"password": "x"}, headers={"X-Forwarded-For": "203.0.113.1"})
    blocked = client.post("/wmv/login", data={"password": "x"}, headers={"X-Forwarded-For": "203.0.113.1"})
    other = client.post("/wmv/login", data={"password": "x"}, headers={"X-Forwarded-For": "203.0.113.2"})
    assert blocked.status_code == 429 and other.status_code == 401


# ── pages + nav ──

@pytest.mark.parametrize("page,static", [("/wmv/", "mindmap.html"), ("/wmv/ideas", "ideas.html"),
                                         ("/wmv/gaps", "gaps.html"), ("/wmv/copy", "copy.html"),
                                         ("/wmv/scripts", "scripts.html"), ("/wmv/library", "library.html")])
def test_every_page_includes_shared_nav(session, page, static):
    html = session.get(page).text
    assert '<nav id="wmv-nav"></nav>' in html and '<script src="nav.js"></script>' in html


def test_nav_js_lists_the_current_pages(client):
    js = client.get("/wmv/nav.js").text
    for label in ("Mind map", "Reels", "Ideas", "Library", "Clean up"):
        assert f"'{label}'" in js
    for gone in ("Gaps", "Copy", "Scripts"):
        assert f"'{gone}'" not in js
    assert "f4c430" not in js.lower()


# ── pull-approved.mjs against the bundle (dry run: marks nothing) ──

@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_pull_approved_dry_run_marks_nothing(session, tmp_path):
    if not PULL_SCRIPT.exists() or not VO_SCRIPTS.exists():
        pytest.skip("hyperframes project not present")
    script_id = _script(session, "the group chat that never decides")
    bundle = session.get("/wmv/api/exports?status=approved", headers=BEARER).json()
    fixture = tmp_path / "bundle.json"
    fixture.write_text(json.dumps(bundle))
    target = tmp_path / "vo-scripts.json"
    shutil.copy(VO_SCRIPTS, target)
    before = target.read_bytes()
    proc = subprocess.run(["node", str(PULL_SCRIPT), "--dry", "--from", str(fixture), "--file", str(target)],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert f"+ studio-{script_id}-" in proc.stdout and "Nothing marked exported." in proc.stdout
    assert target.read_bytes() == before
    assert session.get(f"/wmv/api/scripts/{script_id}").json()["status"] == "approved"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_pull_approved_script_id_from_key():
    if not PULL_SCRIPT.exists():
        pytest.skip("pull-approved.mjs not present")
    code = (f"import('{PULL_SCRIPT.as_uri()}').then(m => console.log(JSON.stringify("
            "[m.scriptIdFromKey('studio-42-the-plan'), m.scriptIdFromKey('vox2-guess')])))")
    proc = subprocess.run(["node", "--input-type=module", "-e", code], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == [42, None]
