"""Video builds: queueing from the site, the worker API (docs/builder-api.md), stages and the idea detail."""
from __future__ import annotations

import copy
import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import build_files, builds, config, ideas_store, script_timing, store
from reels_kg.wmv.db import WMVDB

from .content_helpers import mock_providers  # noqa: F401

BEARER = {"Authorization": "Bearer test-token-123"}
KEY = "WMV_X_dubai.mp4"
HOOK_KEY = "WMV_X_dubai_hookB.mp4"


def base_draft() -> dict:
    def ln(n, say, sl, **kw):
        return {"say": say, "on_screen": kw.get("on_screen", ""), "visual": "", "voiced": bool(say), "at": float(n),
                "dur": 1.0, "extra": {"n": n, "script_line": sl}}
    return {"conceptTitle": "Guess", "hooks": {"a": {"say": "Hook A", "on_screen": "A"}, "b": {"say": "Hook B", "on_screen": "B"}},
            "lines": [ln(1, "One.", 1), ln(2, "", None, on_screen="SWIPE"), ln(3, "Three.", 2)],
            "recovered": {"concept": "zzz", "project_dir": "videos/WMV_X"}}


@pytest.fixture
def libdir(tmp_path, monkeypatch):
    lib = tmp_path / "library"
    lib.mkdir()
    monkeypatch.setattr(config, "WMV_LIBRARY_DIR", lib)
    monkeypatch.setattr(config, "WMV_MEDIA_DIR", tmp_path / "media")
    return lib


@pytest.fixture
def client(wmv_config, mock_providers, libdir, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "WMV_WORKER", False)
    with TestClient(app, base_url="http://testserver") as c:
        yield c


@pytest.fixture
def db(client):
    database = WMVDB(config.WMV_DB_PATH)
    store.ensure_schema(database)
    yield database
    database.close()


@pytest.fixture
def world(db):
    """An idea with a reel script (v1, approved, tied to a video project) and a finished full-cut video built from v1."""
    idea = ideas_store.create_idea(db, "Guess the number", pitch="p")
    script = store.create_script(db, "recovered", idea_id=idea)
    store.add_script_version(db, script, base_draft(), {}, "voxA", status="approved")
    store.update_script(db, script, build_key="x", hook_pick="a")
    piece = ideas_store.add_output(db, idea, "video", KEY, city="dubai", script_id=script, cut="full", script_version=1)
    return {"idea": idea, "script": script, "piece": piece["id"], "code": piece["code"]}


def edit(client, script_id: int, mutate) -> dict:
    draft = copy.deepcopy(client.get(f"/wmv/api/scripts/{script_id}", headers=BEARER).json()["draft"])
    mutate(draft)
    res = client.put(f"/wmv/api/scripts/{script_id}", json={"draft": draft}, headers=BEARER)
    assert res.status_code == 200, res.text
    return res.json()


def say_edit(draft: dict) -> None:
    draft["lines"][0]["say"] = "Uno."


def screen_edit(draft: dict) -> None:
    draft["lines"][2]["on_screen"] = "THREE"


def rebuild(client, world, **kw):
    return client.post(f"/wmv/api/pieces/{world['piece']}/rebuild", json={"script_id": world["script"]}, headers=BEARER, **kw)


def claim(client, worker="testmac"):
    return client.post("/wmv/api/builds/claim", json={"worker": worker}, headers=BEARER)


def upload(client, build_id: int, name: str, data: bytes, chunk: int = 512 * 1024) -> None:
    start = client.post(f"/wmv/api/builds/{build_id}/files/{name}/start",
                        json={"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}, headers=BEARER)
    assert start.status_code == 200, start.text
    uid = start.json()["upload_id"]
    for i in range(0, len(data), chunk):
        res = client.put(f"/wmv/api/builds/{build_id}/files/{name}/{uid}/{i // chunk}", content=data[i:i + chunk],
                         headers={**BEARER, "Content-Type": "application/octet-stream"})
        assert res.status_code == 200, res.text
    done = client.post(f"/wmv/api/builds/{build_id}/files/{name}/{uid}/finish", json={}, headers=BEARER)
    assert done.status_code == 200, done.text
    assert done.json() == {"name": name, "bytes": len(data)}


def storyboard(client, build_id: int, option="A", name="option-A-1.jpg"):
    upload(client, build_id, name, b"JPEGDATA" + option.encode())
    res = client.post(f"/wmv/api/builds/{build_id}/storyboard", headers=BEARER,
                      json={"option": option, "title": f"Look {option}", "note": "n", "files": [name]})
    assert res.status_code == 200, res.text


def to_waiting(client, build_id: int, options=("A",)) -> None:
    assert claim(client).status_code == 200
    for o in options:
        storyboard(client, build_id, o, f"option-{o}-1.jpg")
    assert client.post(f"/wmv/api/builds/{build_id}/finish", json={"status": "waiting_approval"}, headers=BEARER).status_code == 200


def approve(client, build_id: int, which: int | None = None) -> dict:
    boards = client.get(f"/wmv/api/builds/{build_id}", headers=BEARER).json()["storyboards"]
    sid = boards[0]["id"] if which is None else which
    res = client.post(f"/wmv/api/builds/{build_id}/storyboards/{sid}/approve", headers=BEARER)
    assert res.status_code == 200, res.text
    return res.json()


def age_heartbeat(db: WMVDB, build_id: int, minutes: int) -> None:
    old = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    db.conn.execute("UPDATE build_requests SET heartbeat_at=?, claimed_at=? WHERE id=?", (old, old, build_id))
    db.conn.commit()


# ── queueing rules ──

def test_should_refuse_a_rebuild_when_the_script_did_not_change(client, world):
    assert rebuild(client, world).status_code == 409


def test_should_queue_a_rebuild_after_an_edit_and_reserve_the_next_code(client, world):
    edit(client, world["script"], say_edit)
    res = rebuild(client, world)
    assert res.status_code == 201
    body = res.json()
    assert (body["kind"], body["step"], body["status"], body["path"]) == ("reel_rebuild", "storyboard", "queued", "voice")
    assert body["new_piece_code"] != world["code"] and body["base_version"] == 1 and body["script_version"] == 2


def test_should_refuse_a_second_open_build_for_the_same_piece(client, world):
    edit(client, world["script"], say_edit)
    rebuild(client, world)
    assert rebuild(client, world).status_code == 409


def test_should_refuse_to_rebuild_a_carousel(client, db, world):
    cid = ideas_store.add_output(db, world["idea"], "carousel", "a01-x", city="dubai", design="d1")["id"]
    res = client.post(f"/wmv/api/pieces/{cid}/rebuild", json={"script_id": world["script"]}, headers=BEARER)
    assert res.status_code == 422 and "studio" in res.json()["detail"]


def test_should_answer_429_when_the_daily_cap_is_used_up(client, world, monkeypatch):
    monkeypatch.setattr(config, "WMV_BUILD_DAILY_CAP", 1)
    edit(client, world["script"], say_edit)
    assert rebuild(client, world).status_code == 201
    other = ideas_store.add_output(WMVDB(config.WMV_DB_PATH), world["idea"], "video", HOOK_KEY, city="dubai",
                                   script_id=world["script"], cut="hook", hook_id="B", script_version=1)
    res = client.post(f"/wmv/api/pieces/{other['id']}/rebuild", json={"script_id": world["script"]}, headers=BEARER)
    assert res.status_code == 429 and "limit" in res.json()["detail"]


def test_should_choose_the_ai_path_for_on_screen_changes(client, world):
    edit(client, world["script"], screen_edit)
    assert rebuild(client, world).json()["path"] == "ai"


def test_should_choose_the_ai_path_for_a_script_without_a_build_key(client, db, world):
    store.update_script(db, world["script"], build_key="")
    edit(client, world["script"], say_edit)
    assert rebuild(client, world).json()["path"] == "ai"


def test_should_keep_the_caption_when_say_is_unchanged_and_clear_it_when_edited(client, db, world):
    draft = base_draft()
    draft["lines"][0]["caption"] = "{{x}} One."
    store.add_script_version(db, world["script"], draft, {}, "voxA")
    edit(client, world["script"], lambda d: d["lines"][2].update(on_screen="Q"))
    kept = client.get(f"/wmv/api/scripts/{world['script']}", headers=BEARER).json()["draft"]["lines"]
    edit(client, world["script"], say_edit)
    cleared = client.get(f"/wmv/api/scripts/{world['script']}", headers=BEARER).json()["draft"]["lines"]
    assert (kept[0]["caption"], "caption" in cleared[0]) == ("{{x}} One.", False)


def test_should_keep_the_line_mapping_through_a_manual_edit(client, world):
    edit(client, world["script"], say_edit)
    lines = client.get(f"/wmv/api/scripts/{world['script']}", headers=BEARER).json()["draft"]["lines"]
    assert [ln["extra"]["script_line"] for ln in lines] == [1, None, 2]


def test_should_queue_a_new_reel_only_for_an_approved_script_with_the_ai_path(client, db, world):
    idea = ideas_store.create_idea(db, "Fresh idea", pitch="p")
    sid = store.create_script(db, "idea", idea_id=idea)
    store.add_script_version(db, sid, {"hooks": {"a": {"say": "hello"}}, "lines": [{"say": "Line."}]}, {}, "voxA")
    res = client.post(f"/wmv/api/scripts/{sid}/build", json={"hook": "a", "city": "dubai", "style": "voxA"}, headers=BEARER)
    assert res.status_code == 201, res.text
    assert (res.json()["kind"], res.json()["path"], res.json()["piece"]) == ("reel_new", "ai", None)


# ── "Match the reference reel" ──

def reel_idea(db, with_reel: bool = True) -> int:
    """An idea with a reel script; with_reel ties it to its source reel node (shortcode, duration)."""
    idea = ideas_store.create_idea(db, "From a reel", pitch="p")
    if with_reel:
        reel = db.upsert_node("reel", "street-art-quote-collage (DefcvQ0NF4L)",
                              meta={"shortcode": "DefcvQ0NF4L", "url": "https://www.instagram.com/reel/DefcvQ0NF4L/", "duration_seconds": 11.189})
        db.upsert_edge(idea, reel, "derived_from")
    sid = store.create_script(db, "idea", idea_id=idea)
    store.add_script_version(db, sid, {"hooks": {"a": {"say": "hello"}}, "lines": [{"say": "Line."}]}, {}, "maxtype")
    return sid


def test_should_queue_a_reference_build_and_send_the_reel_to_the_worker(client, db):
    sid = reel_idea(db)
    res = client.post(f"/wmv/api/scripts/{sid}/build", json={"hook": "a", "city": "dubai", "style": "reference"}, headers=BEARER)
    assert res.status_code == 201, res.text
    build = claim(client).json()["build"]
    assert {k: build["reference"][k] for k in ("shortcode", "url", "duration_s")} == {
        "shortcode": "DefcvQ0NF4L", "url": "https://www.instagram.com/reel/DefcvQ0NF4L/", "duration_s": 11.19}
    assert build["new_reel"]["style"] == "reference"


def test_should_keep_the_scripts_own_look_on_a_reference_build(client, db):
    sid = reel_idea(db)
    client.post(f"/wmv/api/scripts/{sid}/build", json={"hook": "a", "city": "dubai", "style": "reference"}, headers=BEARER)
    assert store.get_script(db, sid, with_versions=False)["style_id"] == "maxtype"


def test_should_refuse_a_reference_build_for_an_idea_not_made_from_a_reel(client, db):
    sid = reel_idea(db, with_reel=False)
    res = client.post(f"/wmv/api/scripts/{sid}/build", json={"hook": "a", "city": "dubai", "style": "reference"}, headers=BEARER)
    assert res.status_code == 400 and "not made from a reel" in res.json()["detail"]
    assert store.get_script(db, sid, with_versions=False)["status"] != "approved"


def test_should_send_no_reference_for_a_normal_build(client, db):
    sid = reel_idea(db)
    client.post(f"/wmv/api/scripts/{sid}/build", json={"hook": "a", "city": "dubai", "style": "maxtype"}, headers=BEARER)
    assert "reference" not in claim(client).json()["build"]


# ── the worker API ──

def test_should_run_the_whole_lifecycle_through_the_worker_api(client, db, world, libdir):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    first = claim(client).json()["build"]
    assert (first["id"], first["step"], first["path"], first["kind"]) == (build_id, "storyboard", "voice", "reel_rebuild")
    assert first["piece"] == {"code": world["code"], "key": "WMV_X_dubai", "city": "dubai", "cut": "full", "hook_id": None, "project_dir": None}
    assert first["script"]["draft"]["lines"][0]["script_line"] == 1 and first["script"]["build_key"] == "x"
    assert first["changes"] == [{"target": "line 1", "field": "say", "before": "One.", "after": "Uno."}]
    assert first["previous_draft"]["lines"][0]["say"] == "One." and first["storyboard"] is None
    storyboard(client, build_id)
    client.post(f"/wmv/api/builds/{build_id}/heartbeat", json={"stage": "sheet", "log_tail": "line one\nline two"}, headers=BEARER)
    assert client.post(f"/wmv/api/builds/{build_id}/finish", json={"status": "waiting_approval"}, headers=BEARER).status_code == 200
    view = client.get(f"/wmv/api/builds/{build_id}", headers=BEARER).json()
    assert view["status"] == "waiting_approval" and view["last_log"] == "line two"
    assert view["storyboards"][0]["files"][0]["url"].endswith(f"media/builds/{build_id}/option-A-1.jpg")
    approve(client, build_id)
    second = claim(client).json()["build"]
    assert second["step"] == "render" and second["storyboard"]["option"] == "A"
    upload(client, build_id, "WMV_X_dubai_r%d.mp4" % build_id, b"MP4" * 1000)
    reg = client.post(f"/wmv/api/builds/{build_id}/video", json={"file": f"WMV_X_dubai_r{build_id}.mp4", "city": "dubai", "duration_s": 3.1}, headers=BEARER)
    assert reg.status_code == 200
    assert client.post(f"/wmv/api/builds/{build_id}/finish", json={"status": "done"}, headers=BEARER).status_code == 200
    assert reg.json()["piece_code"] == view["new_piece_code"]
    new = next(o for o in ideas_store.list_outputs(db, world["idea"]) if o["key"].endswith(f"_r{build_id}.mp4"))
    old = next(o for o in ideas_store.list_outputs(db, world["idea"]) if o["key"] == KEY)
    assert (new["state"], new["supersedes"], new["cut"], new["city"], new["script_version"]) == ("review", old["id"], "full", "dubai", 2)
    assert new["number"] and old["state"] == "made" and (libdir / new["key"]).read_bytes() == b"MP4" * 1000
    assert client.get(f"/wmv/api/builds/{build_id}", headers=BEARER).json()["status"] == "done"


def test_should_roll_back_when_the_owner_rejects_a_rebuild_storyboard(client, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    to_waiting(client, build_id)
    sid = client.get(f"/wmv/api/builds/{build_id}", headers=BEARER).json()["storyboards"][0]["id"]
    res = client.post(f"/wmv/api/builds/{build_id}/storyboards/{sid}/reject", json={"note": "wrong"}, headers=BEARER)
    assert (res.json()["status"], res.json()["step"]) == ("queued", "rollback")
    assert claim(client).json()["build"]["step"] == "rollback"
    client.post(f"/wmv/api/builds/{build_id}/finish", json={"status": "done"}, headers=BEARER)
    ended = client.get(f"/wmv/api/builds/{build_id}", headers=BEARER).json()
    assert ended["status"] == "cancelled" and "wrong" in ended["error"]


def test_should_take_three_options_for_a_new_reel_and_render_the_picked_one(client, db, world):
    idea = ideas_store.create_idea(db, "Fresh idea", pitch="p")
    sid = store.create_script(db, "idea", idea_id=idea)
    store.add_script_version(db, sid, {"hooks": {"a": {"say": "hello"}}, "lines": [{"say": "Line."}]}, {}, "voxA")
    build_id = client.post(f"/wmv/api/scripts/{sid}/build", json={"hook": "a"}, headers=BEARER).json()["id"]
    to_waiting(client, build_id, ("A", "B", "C"))
    boards = client.get(f"/wmv/api/builds/{build_id}", headers=BEARER).json()["storyboards"]
    assert [b["option"] for b in boards] == ["A", "B", "C"]
    approve(client, build_id, boards[1]["id"])
    render = claim(client).json()["build"]
    assert (render["step"], render["storyboard"]["option"], render["piece"], render["previous_draft"]) == ("render", "B", None, None)


def test_should_go_back_to_the_storyboard_step_with_the_note_and_fail_after_three_rounds(client, db):
    idea = ideas_store.create_idea(db, "Fresh idea", pitch="p")
    sid = store.create_script(db, "idea", idea_id=idea)
    store.add_script_version(db, sid, {"hooks": {"a": {"say": "hello"}}, "lines": [{"say": "Line."}]}, {}, "voxA")
    build_id = client.post(f"/wmv/api/scripts/{sid}/build", json={"hook": "a"}, headers=BEARER).json()["id"]
    for round_no in (1, 2):
        to_waiting(client, build_id)
        board = client.get(f"/wmv/api/builds/{build_id}", headers=BEARER).json()["storyboards"][-1]["id"]
        res = client.post(f"/wmv/api/builds/{build_id}/storyboards/{board}/reject", json={"note": f"no {round_no}"}, headers=BEARER)
        assert (res.json()["status"], res.json()["step"], res.json()["rounds"]) == ("queued", "storyboard", round_no + 1)
    assert claim(client).json()["build"]["new_reel"]["rejections"] == ["no 1", "no 2"]
    storyboard(client, build_id)
    client.post(f"/wmv/api/builds/{build_id}/finish", json={"status": "waiting_approval"}, headers=BEARER)
    board = client.get(f"/wmv/api/builds/{build_id}", headers=BEARER).json()["storyboards"][-1]["id"]
    final = client.post(f"/wmv/api/builds/{build_id}/storyboards/{board}/reject", json={"note": "no 3"}, headers=BEARER).json()
    assert final["status"] == "failed" and "3 times" in final["error"]


def test_should_requeue_a_stale_claim_and_fail_it_after_two_attempts(client, db, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    claim(client)
    age_heartbeat(db, build_id, 30)
    assert claim(client).json()["build"]["id"] == build_id  # swept back to the queue, then claimed again
    assert db.conn.execute("SELECT attempts FROM build_requests WHERE id=?", (build_id,)).fetchone()[0] == 1
    age_heartbeat(db, build_id, 30)
    assert claim(client).status_code == 204
    ended = client.get(f"/wmv/api/builds/{build_id}", headers=BEARER).json()
    assert (ended["status"], ended["error"]) == ("failed", "worker stopped answering")


def test_should_not_requeue_a_claim_with_a_recent_heartbeat(client, db, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    claim(client)
    age_heartbeat(db, build_id, 5)
    assert claim(client).status_code == 204


def test_should_answer_409_to_a_heartbeat_for_a_build_that_was_requeued(client, db, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    claim(client)
    age_heartbeat(db, build_id, 30)
    claim(client)  # the sweep requeues it and this claim takes it again; fail it for real afterwards
    age_heartbeat(db, build_id, 30)
    claim(client)
    res = client.post(f"/wmv/api/builds/{build_id}/heartbeat", json={"stage": "x", "log_tail": ""}, headers=BEARER)
    assert res.status_code == 409


def test_should_tell_a_claimed_worker_about_a_cancel_on_its_next_heartbeat(client, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    claim(client)
    assert client.post(f"/wmv/api/builds/{build_id}/cancel", headers=BEARER).status_code == 200
    beat = client.post(f"/wmv/api/builds/{build_id}/heartbeat", json={"stage": "x", "log_tail": ""}, headers=BEARER)
    assert beat.json() == {"cancelled": True}
    client.post(f"/wmv/api/builds/{build_id}/finish", json={"status": "failed", "error": "cancelled"}, headers=BEARER)
    assert client.get(f"/wmv/api/builds/{build_id}", headers=BEARER).json()["status"] == "cancelled"


def test_should_cancel_a_queued_build_at_once_and_free_the_piece(client, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    assert client.post(f"/wmv/api/builds/{build_id}/cancel", headers=BEARER).json()["status"] == "cancelled"
    assert rebuild(client, world).status_code == 201


def test_should_retry_only_a_failed_build(client, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    assert client.post(f"/wmv/api/builds/{build_id}/retry", headers=BEARER).status_code == 409
    claim(client)
    client.post(f"/wmv/api/builds/{build_id}/finish", json={"status": "failed", "error": "boom"}, headers=BEARER)
    again = client.post(f"/wmv/api/builds/{build_id}/retry", headers=BEARER).json()
    assert (again["status"], again["step"], again["error"]) == ("queued", "storyboard", "")


def test_should_hold_render_steps_when_the_cap_is_reached_but_not_storyboards(client, world, monkeypatch):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    to_waiting(client, build_id)
    approve(client, build_id)
    monkeypatch.setattr(config, "WMV_BUILD_DAILY_CAP", 0)
    assert claim(client).status_code == 204
    assert client.get("/wmv/api/builds/limits", headers=BEARER).json()["cap"] == 0


def test_should_count_a_build_when_its_render_step_is_claimed(client, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    to_waiting(client, build_id)
    assert client.get("/wmv/api/builds/limits", headers=BEARER).json()["builds_today"] == 0
    approve(client, build_id)
    claim(client)
    assert client.get("/wmv/api/builds/limits", headers=BEARER).json()["builds_today"] == 1


def test_should_refuse_the_worker_routes_without_the_bearer_token(client, world):
    assert client.post("/wmv/api/builds/claim", json={"worker": "x"}).status_code == 401


def test_should_record_when_the_mac_builder_last_called(client):
    claim(client, "my-mac")
    limits = client.get("/wmv/api/builds/limits", headers=BEARER).json()
    assert limits["worker"] == "my-mac" and limits["last_seen"]


# ── uploads ──

def test_should_assemble_chunks_and_check_the_sha256(client, world, libdir):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    claim(client)
    data = bytes(range(256)) * 5000  # 1.28 MB: three chunks
    upload(client, build_id, "option-A-1.jpg", data)
    assert build_files.staged(build_id, "option-A-1.jpg").read_bytes() == data


def test_should_reject_an_upload_whose_checksum_does_not_match(client, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    claim(client)
    uid = client.post(f"/wmv/api/builds/{build_id}/files/a.jpg/start", json={"size": 4, "sha256": "0" * 64}, headers=BEARER).json()["upload_id"]
    client.put(f"/wmv/api/builds/{build_id}/files/a.jpg/{uid}/0", content=b"abcd", headers={**BEARER, "Content-Type": "application/octet-stream"})
    res = client.post(f"/wmv/api/builds/{build_id}/files/a.jpg/{uid}/finish", json={}, headers=BEARER)
    assert res.status_code == 400 and res.json()["detail"] == "checksum mismatch"


def test_should_refuse_a_chunk_over_512_kib_and_a_bad_file_name(client, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    claim(client)
    bad = client.post(f"/wmv/api/builds/{build_id}/files/evil.sh/start", json={"size": 4, "sha256": "0" * 64}, headers=BEARER)
    assert bad.status_code == 400
    uid = client.post(f"/wmv/api/builds/{build_id}/files/a.jpg/start", json={"size": 900000, "sha256": "0" * 64}, headers=BEARER).json()["upload_id"]
    big = client.put(f"/wmv/api/builds/{build_id}/files/a.jpg/{uid}/0", content=b"x" * (512 * 1024 + 1), headers={**BEARER, "Content-Type": "application/octet-stream"})
    assert big.status_code == 413


def test_should_refuse_a_storyboard_that_names_a_file_never_uploaded(client, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    claim(client)
    res = client.post(f"/wmv/api/builds/{build_id}/storyboard", headers=BEARER, json={"option": "A", "title": "t", "note": "", "files": ["nope.jpg"]})
    assert res.status_code == 400


def test_should_serve_a_storyboard_image_only_to_a_logged_in_page(client, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    to_waiting(client, build_id)
    assert client.get(f"/wmv/media/builds/{build_id}/option-A-1.jpg", headers=BEARER).status_code == 200
    assert client.get(f"/wmv/media/builds/{build_id}/option-A-1.jpg").status_code == 401


# ── stage rail, detail, notifications ──

def stage(db, idea_id):
    return ideas_store.to_public(db.get_node(idea_id))["stage"]


def test_should_show_building_while_a_build_is_open_and_storyboarded_after_a_pick_without_a_piece(client, db):
    idea = ideas_store.create_idea(db, "Fresh idea", pitch="p")
    sid = store.create_script(db, "idea", idea_id=idea)
    store.add_script_version(db, sid, {"hooks": {"a": {"say": "hello"}}, "lines": [{"say": "Line."}]}, {}, "voxA")
    build_id = client.post(f"/wmv/api/scripts/{sid}/build", json={"hook": "a"}, headers=BEARER).json()["id"]
    assert stage(db, idea) == "building"
    to_waiting(client, build_id)
    approve(client, build_id)
    client.post(f"/wmv/api/builds/{build_id}/cancel", headers=BEARER)
    claim(client)  # the cancelled build is no longer queued
    assert stage(db, idea) == "storyboarded"


def test_should_not_move_a_made_idea_back_when_a_build_opens(client, db, world):
    edit(client, world["script"], say_edit)
    rebuild(client, world)
    assert stage(db, world["idea"]) == "made"


def test_should_ignore_a_picked_storyboard_for_an_older_script_version(client, db):
    idea = ideas_store.create_idea(db, "Fresh idea", pitch="p")
    sid = store.create_script(db, "idea", idea_id=idea)
    store.add_script_version(db, sid, {"hooks": {"a": {"say": "hello"}}, "lines": [{"say": "Line."}]}, {}, "voxA")
    build_id = client.post(f"/wmv/api/scripts/{sid}/build", json={"hook": "a"}, headers=BEARER).json()["id"]
    to_waiting(client, build_id)
    approve(client, build_id)
    client.post(f"/wmv/api/builds/{build_id}/cancel", headers=BEARER)
    store.add_script_version(db, sid, {"hooks": {"a": {"say": "hello"}}, "lines": [{"say": "Changed."}]}, {}, "voxA")
    assert ideas_store.refresh_stage(db, idea) == "scripted"


def test_should_store_a_carousel_look_approval_and_mark_the_idea_storyboarded(client, db):
    idea = ideas_store.create_idea(db, "Carousel idea", pitch="p")
    sid = store.create_script(db, "idea", idea_id=idea, kind="carousel")
    store.add_script_version(db, sid, {"id": "i10-x", "slides": []}, {}, None)
    res = client.post(f"/wmv/api/scripts/{sid}/look-approval", json={"design": "editorial", "city": "dubai"}, headers=BEARER)
    assert res.status_code == 201 and res.json()["design"] == "editorial"
    detail = client.get(f"/wmv/api/ideas/{idea}", headers=BEARER).json()
    assert stage(db, idea) == "storyboarded" and detail["scripts"][0]["approval"]["design"] == "editorial"


def test_should_carry_builds_storyboards_and_rebuild_offers_in_the_idea_detail(client, world):
    edit(client, world["script"], say_edit)
    detail = client.get(f"/wmv/api/ideas/{world['idea']}", headers=BEARER).json()
    out = next(o for o in detail["outputs"] if o["key"] == KEY)
    assert out["rebuild"]["path"] == "voice" and out["rebuild"]["texts"] == ["Line 1 voice: “One.” → “Uno.”"]
    assert out["rebuild"]["next_code"].endswith(".2")
    build_id = rebuild(client, world).json()["id"]
    to_waiting(client, build_id)
    detail = client.get(f"/wmv/api/ideas/{world['idea']}", headers=BEARER).json()
    out = next(o for o in detail["outputs"] if o["key"] == KEY)
    assert out["rebuild"] is None and out["open_build"]["id"] == build_id
    assert detail["builds"][0]["storyboards"][0]["option"] == "A" and detail["builder"]["cap"] == config.WMV_BUILD_DAILY_CAP


def test_should_mark_the_new_piece_and_the_replaced_one_in_the_detail_and_let_the_owner_accept_it(client, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    to_waiting(client, build_id)
    approve(client, build_id)
    claim(client)
    name = f"WMV_X_dubai_r{build_id}.mp4"
    upload(client, build_id, name, b"MP4")
    code = client.post(f"/wmv/api/builds/{build_id}/video", json={"file": name, "city": "dubai", "duration_s": 1}, headers=BEARER).json()["piece_code"]
    client.post(f"/wmv/api/builds/{build_id}/finish", json={"status": "done"}, headers=BEARER)
    outs = client.get(f"/wmv/api/ideas/{world['idea']}", headers=BEARER).json()["outputs"]
    old, new = next(o for o in outs if o["key"] == KEY), next(o for o in outs if o["key"] == name)
    assert (old["replaced_by"], new["supersedes_code"], new["code"], new["state"]) == (code, world["code"], code, "review")
    assert client.post(f"/wmv/api/pieces/{new['id']}/state", json={"state": "made"}, headers=BEARER).json()["state"] == "made"
    assert client.post(f"/wmv/api/pieces/{new['id']}/state", json={"state": "made"}, headers=BEARER).status_code == 409


def test_should_record_events_for_a_storyboard_a_finished_build_and_a_failure(client, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    to_waiting(client, build_id)
    kinds = [e["kind"] for e in client.get("/wmv/api/builds/events?since=0", headers=BEARER).json()["events"]]
    assert kinds == ["storyboard_ready"]
    approve(client, build_id)
    claim(client)
    client.post(f"/wmv/api/builds/{build_id}/finish", json={"status": "failed", "error": "boom"}, headers=BEARER)
    events = client.get("/wmv/api/builds/events?since=0", headers=BEARER).json()["events"]
    assert [e["kind"] for e in events] == ["storyboard_ready", "build_failed"]
    assert client.get(f"/wmv/api/builds/events?since={events[0]['id']}", headers=BEARER).json()["events"][0]["kind"] == "build_failed"


def test_should_list_builds_by_idea_and_status(client, world):
    edit(client, world["script"], say_edit)
    build_id = rebuild(client, world).json()["id"]
    listed = client.get(f"/wmv/api/builds?idea_id={world['idea']}&status=queued", headers=BEARER).json()
    assert [b["id"] for b in listed["builds"]] == [build_id]
    assert client.get(f"/wmv/api/builds?idea_id={world['idea']}&status=done", headers=BEARER).json()["builds"] == []


# ── piece clock ──

RECOVERED = {"hook_extra": {"a": {"frames": 194, "dur_s": 6.4667, "vo_at": 0.25, "vo_dur": 5.847}},
             "outputs": {"WMV_Explainer_dubai_hookA.mp4": {}, "WMV_Vox2_guess_dubai_hookB.mp4": {"hook_len_s": 4.8, "joined_at_s": 4.0},
                         "WMV_Vox2_x_dubai_hookC.mp4": {"hook_len_s": 3.0, "joined_at_s": 3.0}}}


def test_should_shift_an_explainer_hook_cut_by_the_hook_length():
    clock = script_timing.piece_clock(RECOVERED, "WMV_Explainer_dubai_hookA.mp4", "hook", "A")
    assert (clock["time_offset_s"], clock["hook_dur_s"], clock["replaces_line_1"]) == (6.47, 6.47, False)


def test_should_shift_a_vox2_hook_cut_by_hook_length_minus_joined_at_and_replace_line_one():
    clock = script_timing.piece_clock(RECOVERED, "WMV_Vox2_guess_dubai_hookB.mp4", "hook", "B")
    assert (clock["time_offset_s"], clock["hook_dur_s"], clock["replaces_line_1"]) == (0.8, 4.8, True)


def test_should_not_shift_a_full_cut():
    assert script_timing.piece_clock(RECOVERED, "WMV_Explainer_dubai.mp4", "full", "")["time_offset_s"] == 0.0


def test_should_report_no_offset_when_the_data_is_missing():
    clock = script_timing.piece_clock({}, "WMV_Explainer_dubai_hookA.mp4", "hook", "A")
    assert clock["time_offset_s"] is None and clock["hook_dur_s"] is None


def test_should_move_line_times_and_silent_stretches_to_the_pieces_clock():
    lines = [{"say": "a", "voiced": True, "at": 0.3, "dur": 1.0}, {"say": "b", "voiced": True, "at": 2.0, "dur": 1.0},
             {"say": "c", "voiced": True, "at": 10.0, "dur": 1.0}]
    clock = script_timing.piece_clock(RECOVERED, "WMV_Vox2_guess_dubai_hookB.mp4", "hook", "B")
    result = script_timing.analyse_piece(lines, {}, clock)
    assert [(x["n"], x["at"], x["replaced"]) for x in result["lines"]] == [(1, None, True), (2, 2.8, False), (3, 10.8, False)]
    assert {"from": 4.8, "to": 10.8} in result["silences"]


def test_should_show_base_times_when_a_piece_has_no_clock():
    clock = script_timing.piece_clock({}, "x.mp4", "hook", "A")
    assert script_timing.analyse_piece([{"say": "a", "voiced": True, "at": 1, "dur": 1}], {}, clock)["lines"] == []


def test_should_expose_the_clock_per_piece_in_the_idea_detail(client, db, world):
    draft = base_draft()
    draft["recovered"] = {**draft["recovered"], **RECOVERED}
    store.add_script_version(db, world["script"], draft, {}, "voxA")
    pid = ideas_store.add_output(db, world["idea"], "video", "WMV_Explainer_dubai_hookA.mp4", city="dubai", script_id=world["script"],
                                 cut="hook", hook_id="A", script_version=2)["id"]
    outs = client.get(f"/wmv/api/ideas/{world['idea']}", headers=BEARER).json()["outputs"]
    out = next(o for o in outs if o["id"] == pid)
    assert (out["time_offset_s"], out["hook_dur_s"], out["replaces_line_1"]) == (6.47, 6.47, False)
    timing = client.get(f"/wmv/api/scripts/{world['script']}?piece={pid}", headers=BEARER).json()["piece_timing"]
    assert timing["lines"][0]["at"] == 7.47


# ── the editor: project folder on a piece, and the no-AI "render this edit" ──

def test_should_refuse_render_edit_when_the_piece_has_no_project_folder(client, db, world):
    idea = ideas_store.create_idea(db, "No project", pitch="p")
    script = store.create_script(db, "idea", idea_id=idea)
    store.add_script_version(db, script, {"hooks": {"a": {"say": "hi"}}, "lines": [{"say": "Line."}]}, {}, "voxA")
    piece = ideas_store.add_output(db, idea, "video", "WMV_NoProject_dubai.mp4", city="dubai", script_id=script, script_version=1)
    res = client.post(f"/wmv/api/pieces/{piece['id']}/render-edit", headers=BEARER)
    assert res.status_code == 409 and "project folder" in res.json()["detail"]


def test_should_refuse_a_project_folder_outside_videos(client, world):
    for bad in ("/etc/passwd", "videos/../secrets", "other/place"):
        res = client.put(f"/wmv/api/pieces/{world['piece']}/project", json={"project_dir": bad}, headers=BEARER)
        assert res.status_code == 422


def test_should_render_an_edit_as_a_new_piece_without_storyboard_or_cap(client, db, world, monkeypatch):
    monkeypatch.setattr(config, "WMV_BUILD_DAILY_CAP", 0)  # a direct render is off the daily limit
    put = client.put(f"/wmv/api/pieces/{world['piece']}/project", json={"project_dir": "videos/recreate/I-1-test"}, headers=BEARER)
    assert put.json()["project_dir"] == "videos/recreate/I-1-test"
    assert client.get(f"/wmv/api/pieces/{world['piece']}/editor", headers=BEARER).json()["project_dir"] == "videos/recreate/I-1-test"
    queued = client.post(f"/wmv/api/pieces/{world['piece']}/render-edit", headers=BEARER)
    assert queued.status_code == 201
    build_id = queued.json()["id"]
    assert client.post(f"/wmv/api/pieces/{world['piece']}/render-edit", headers=BEARER).status_code == 409  # one at a time
    build = claim(client).json()["build"]
    assert (build["step"], build["path"], build["kind"]) == ("render", "direct", "reel_rebuild")
    assert build["piece"]["project_dir"] == "videos/recreate/I-1-test" and build["changes"] == []
    name = f"WMV_X_dubai_r{build_id}.mp4"
    upload(client, build_id, name, b"MP4" * 500)
    body = {"file": name, "city": "dubai", "duration_s": 3.0, "project_dir": "videos/recreate/I-1-test"}
    assert client.post(f"/wmv/api/builds/{build_id}/video", json=body, headers=BEARER).status_code == 200
    assert client.post(f"/wmv/api/builds/{build_id}/finish", json={"status": "done"}, headers=BEARER).status_code == 200
    new = next(o for o in ideas_store.list_outputs(db, world["idea"]) if o["key"] == name)
    assert (new["state"], new["supersedes"], new["project_dir"]) == ("review", world["piece"], "videos/recreate/I-1-test")
    assert builds.builds_today(db) == 0
