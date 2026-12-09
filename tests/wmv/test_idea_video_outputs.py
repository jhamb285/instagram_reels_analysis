"""POST /api/ideas/{id}/outputs: register a finished video against an existing idea, and how the Library wall shows it."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import config, hook_scores, ideas_store, library, store
from reels_kg.wmv.db import WMVDB

from .content_helpers import mock_providers  # noqa: F401

BEARER = {"Authorization": "Bearer test-token-123"}
DUBAI = "WMV_Vox2_friday_dubai.mp4"
BANGALORE = "WMV_Vox2_friday_bangalore.mp4"
HOOK_A = "Friday is not your biggest night."
HOOK_B = "Which night is busiest?"


@pytest.fixture
def libdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    lib = tmp_path / "library"
    lib.mkdir()
    for name in (DUBAI, BANGALORE):
        (lib / name).write_bytes(b"mp4-bytes")
    monkeypatch.setattr(config, "WMV_LIBRARY_DIR", lib)
    monkeypatch.setattr(config, "WMV_MEDIA_DIR", tmp_path / "media")
    return lib


@pytest.fixture
def client(wmv_config, mock_providers, libdir, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "WMV_WORKER", False)
    with TestClient(app, base_url="http://testserver") as c:
        yield c


def _db() -> WMVDB:
    db = WMVDB(config.WMV_DB_PATH)
    store.ensure_schema(db)
    return db


def _make_idea(db: WMVDB, title: str) -> int:
    return ideas_store.create_idea(db, title, pitch="Friday loses to Sunday.", pillar="Curiosity Gap",
                                   emotion="curiosity", format="vox", storyline="myth bust")


def _make_script(db: WMVDB, idea_id: int, style: str = "voxA", pick: str | None = "b") -> int:
    script_id = store.create_script(db, "idea", idea_id=idea_id)
    store.add_script_version(db, script_id, {"hooks": {"a": {"say": HOOK_A}, "b": {"say": HOOK_B}},
                                             "lines": [{"say": "Line one."}, {"say": "Line two."}]}, {}, style)
    if pick:
        store.update_script(db, script_id, hook_pick=pick)
    return script_id


@pytest.fixture
def world(client):
    db = _db()
    idea = _make_idea(db, "Busiest night")
    other = _make_idea(db, "Another idea")
    out = {"idea": idea, "other": other, "script": _make_script(db, idea), "other_script": _make_script(db, other)}
    db.close()
    return out


def _post(client, idea_id: int, **body):
    return client.post(f"/wmv/api/ideas/{idea_id}/outputs", json={"kind": "video", **body}, headers=BEARER)


def _wall(client) -> dict:
    return client.get("/wmv/api/library/wall", headers=BEARER).json()


def _video(client, file: str) -> dict:
    return next(v for v in _wall(client)["videos"] if v["file"] == file)


def test_should_register_a_video_against_an_existing_idea(client, world) -> None:
    res = _post(client, world["idea"], file=DUBAI, city="dubai", script_id=world["script"], design="voxA")

    body = res.json()
    assert (res.status_code, body["kind"], body["key"], body["city"], body["script_id"], body["created"]) == (
        201, "video", DUBAI, "dubai", world["script"], True)


def test_should_number_the_video_after_every_catalogue_number(client, world) -> None:
    first = _post(client, world["idea"], file=DUBAI, city="dubai").json()
    second = _post(client, world["idea"], file=BANGALORE, city="bangalore").json()

    catalogue_top = len(ideas_store.video_catalogue_numbers())
    assert (first["number"], second["number"]) == (catalogue_top + 1, catalogue_top + 2)


def test_should_return_the_library_code_and_links(client, world) -> None:
    body = _post(client, world["idea"], file=DUBAI, city="dubai").json()

    assert (body["code"], body["links"]["library"]) == (f"{body['idea_number']}.1", f"library#{body['idea_number']}.1")
    assert body["legacy_code"] == f"V-{body['number']:02d}"


def test_should_move_the_idea_stage_to_made(client, world) -> None:
    db = _db()
    before = ideas_store.to_public(db.get_node(world["idea"]))["stage"]
    db.close()

    body = _post(client, world["idea"], file=DUBAI).json()

    assert (before != "made", body["stage"]) == (True, "made")


def test_should_list_the_video_under_made_from_this_idea(client, world) -> None:
    _post(client, world["idea"], file=DUBAI, city="dubai")

    outputs = client.get(f"/wmv/api/ideas/{world['idea']}", headers=BEARER).json()["outputs"]

    assert [(o["kind"], o["key"]) for o in outputs] == [("video", DUBAI)]


def test_should_be_idempotent_for_the_same_file(client, world) -> None:
    first = _post(client, world["idea"], file=DUBAI, city="dubai")
    again = _post(client, world["idea"], file=DUBAI, city="dubai")

    assert (again.status_code, again.json()["id"], again.json()["number"], again.json()["created"]) == (
        200, first.json()["id"], first.json()["number"], False)


def test_should_not_add_a_second_row_when_the_same_file_is_posted_again(client, world) -> None:
    _post(client, world["idea"], file=DUBAI, city="dubai")
    _post(client, world["idea"], file=DUBAI, city="dubai")

    db = _db()
    count = db.conn.execute("SELECT COUNT(*) FROM idea_outputs WHERE key=?", (DUBAI,)).fetchone()[0]
    db.close()
    assert count == 1


def test_should_reject_a_file_recorded_against_another_idea(client, world) -> None:
    _post(client, world["idea"], file=DUBAI)

    res = _post(client, world["other"], file=DUBAI)

    assert res.status_code == 409


def test_should_answer_404_when_the_file_is_not_in_the_library_folder(client, world) -> None:
    res = _post(client, world["idea"], file="WMV_Missing.mp4")

    assert (res.status_code, "library folder" in res.json()["detail"]) == (404, True)


def test_should_answer_404_for_an_unknown_idea(client, world) -> None:
    res = _post(client, 999999, file=DUBAI)

    assert res.status_code == 404


def test_should_answer_404_for_a_node_that_is_not_an_idea(client, world) -> None:
    db = _db()
    reel = db.upsert_node("reel", "A reel")
    db.close()

    res = _post(client, reel, file=DUBAI)

    assert res.status_code == 404


@pytest.mark.parametrize("name", ["../secret.mp4", "clip.mov", "has space.mp4", ".hidden.mp4", "a/b.mp4"])
def test_should_reject_a_bad_file_name(client, world, name) -> None:
    res = _post(client, world["idea"], file=name)

    assert res.status_code == 400


def test_should_reject_a_script_of_another_idea(client, world) -> None:
    res = _post(client, world["idea"], file=DUBAI, script_id=world["other_script"])

    assert (res.status_code, "does not belong" in res.json()["detail"]) == (400, True)


def test_should_answer_404_for_an_unknown_script(client, world) -> None:
    res = _post(client, world["idea"], file=DUBAI, script_id=987654)

    assert res.status_code == 404


def test_should_reject_an_unknown_city(client, world) -> None:
    res = _post(client, world["idea"], file=DUBAI, city="paris")

    assert res.status_code == 422


def test_should_require_auth(client, world) -> None:
    res = client.post(f"/wmv/api/ideas/{world['idea']}/outputs", json={"kind": "video", "file": DUBAI})

    assert res.status_code in (401, 403)


def test_should_put_the_video_on_the_wall_with_number_idea_and_hook(client, world) -> None:
    number = _post(client, world["idea"], file=DUBAI, city="dubai", script_id=world["script"]).json()["number"]

    video = _video(client, DUBAI)

    assert (video["number"], video["idea"]["code"], video["idea"]["storyline"], video["line"], video["title"],
            video["style"], video["city"], video["exists"], video["url"]) == (
        number, "I-%03d" % ideas_store.to_public(_idea_row(world["idea"]))["number"], "myth bust", HOOK_B,
        "Busiest night", "voxA", "dubai", True, f"media/library/{DUBAI}")


def _idea_row(idea_id: int):
    db = _db()
    try:
        return db.get_node(idea_id)
    finally:
        db.close()


def test_should_give_the_wall_concept_the_script_lines_and_hooks(client, world) -> None:
    _post(client, world["idea"], file=DUBAI, script_id=world["script"])

    concept = next(c for c in _wall(client)["concepts"] if c["id"] == f"idea-{world['idea']}")

    assert ([line["say"] for line in concept["script"]], [(h["hook"], h["pick"]) for h in concept["hooks"]]) == (
        ["Line one.", "Line two."], [("A", False), ("B", True)])


def test_should_open_with_the_first_hook_when_no_hook_was_picked(client, world) -> None:
    db = _db()
    script = _make_script(db, world["idea"], pick=None)
    db.close()
    _post(client, world["idea"], file=DUBAI, script_id=script)

    assert _video(client, DUBAI)["line"] == HOOK_A


def test_should_fall_back_to_the_ideas_newest_script_when_none_was_given(client, world) -> None:
    _post(client, world["idea"], file=DUBAI)

    assert _video(client, DUBAI)["line"] == HOOK_B


def test_should_carry_the_hook_score_of_the_opening_line(client, world) -> None:
    db = _db()
    hook_scores.put(db, HOOK_B, {"score": 66, "verdict": "OK", "weakest": "", "checks": {}, "flags": []})
    db.close()
    _post(client, world["idea"], file=DUBAI, script_id=world["script"])

    score = _video(client, DUBAI)["hook_score"]

    assert score["score"] == 66


def test_should_group_both_cities_under_one_concept(client, world) -> None:
    _post(client, world["idea"], file=DUBAI, city="dubai")
    _post(client, world["idea"], file=BANGALORE, city="bangalore")

    wall = _wall(client)

    assert ([v["concept"] for v in wall["videos"] if v["file"] in (DUBAI, BANGALORE)],
            len([c for c in wall["concepts"] if c["id"] == f"idea-{world['idea']}"])) == ([f"idea-{world['idea']}"] * 2, 1)


def test_should_not_show_a_recorded_video_whose_file_is_gone(client, world, libdir) -> None:
    _post(client, world["idea"], file=DUBAI)
    (libdir / DUBAI).unlink()

    assert DUBAI not in [v["file"] for v in _wall(client)["videos"]]


def test_should_not_list_the_video_twice_when_the_catalogue_has_it(client, world, monkeypatch) -> None:
    cat = library.catalog()
    entry = {"file": DUBAI, "concept": cat["concepts"][0]["id"], "style": "voxA", "kind": "full", "line": "x"}
    monkeypatch.setattr(library, "catalog", lambda: {**cat, "items": [*cat["items"], entry]})
    _post(client, world["idea"], file=DUBAI)

    assert [v["file"] for v in _wall(client)["videos"]].count(DUBAI) == 1


def test_should_keep_the_catalogue_numbers_when_a_video_is_added(client, world) -> None:
    before = {v["file"]: v["number"] for v in _wall(client)["videos"]}
    _post(client, world["idea"], file=DUBAI)

    after = {v["file"]: v["number"] for v in _wall(client)["videos"] if v["file"] in before}

    assert after == before


@pytest.fixture(scope="module")
def backfill():
    path = Path(__file__).resolve().parents[2] / "scripts/backfill_ideas.py"
    spec = importlib.util.spec_from_file_location("backfill_ideas_outputs", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


def test_should_leave_the_output_intact_when_the_backfill_runs_again(client, world, libdir, backfill, tmp_path) -> None:
    posted = _post(client, world["idea"], file=DUBAI, city="dubai", script_id=world["script"]).json()
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"kinds": {"full": "Full"}, "concepts": [
        {"id": "c1", "code": "V2·1", "name": "Guess", "idea": "x", "script": [{"say": "Hi."}], "hooks": []}],
        "items": [{"file": "one.mp4", "concept": "c1", "style": "voxA", "kind": "full"}]}), encoding="utf-8")
    bank = tmp_path / "bank.json"
    bank.write_text(json.dumps({"hooks": []}), encoding="utf-8")
    opts = backfill.Options(db_path=config.WMV_DB_PATH, library_dir=libdir, specs_dirs=[], catalog=catalog, hook_bank=bank)

    backfill.execute(opts, dry_run=False)
    backfill.execute(opts, dry_run=False)

    db = _db()
    rows = db.conn.execute("SELECT id, idea_id, number FROM idea_outputs WHERE key=?", (DUBAI,)).fetchall()
    db.close()
    assert [(r["id"], r["idea_id"], r["number"]) for r in rows] == [(posted["id"], world["idea"], posted["number"])]
