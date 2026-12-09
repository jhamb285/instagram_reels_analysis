"""The carousel match build: the plan (pictures and credits), the refusals, what the Mac worker claims, the storyboard
wait, registering the rendered carousel and the picture credits the builder reports."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import builds, config, ideas_store, library, look, store
from reels_kg.wmv.db import WMVDB

from .content_helpers import mock_providers  # noqa: F401
from .look_helpers import CODE, SID, add_reel, make_pack, picture_spec, refs_dir  # noqa: F401
from .test_builds import BEARER, approve, claim, storyboard, upload

SHEET = {"carried_by": "pictures", "picture_style": "painted", "slides": [{"n": 1, "grid": "full", "panels": ["x"]}]}


@pytest.fixture
def libdir(tmp_path, monkeypatch):
    lib = tmp_path / "library"
    lib.mkdir()
    monkeypatch.setattr(config, "WMV_LIBRARY_DIR", lib)
    monkeypatch.setattr(config, "WMV_MEDIA_DIR", tmp_path / "media")
    monkeypatch.setattr(library, "CAROUSEL_SCAN_TTL", 0.0)
    library.clear_carousel_cache()
    yield lib
    library.clear_carousel_cache()


@pytest.fixture
def client(wmv_config, mock_providers, libdir, refs_dir, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "WMV_WORKER", False)
    with TestClient(app, base_url="http://testserver") as c:
        yield c


@pytest.fixture
def db(client):
    database = WMVDB(config.WMV_DB_PATH)
    store.ensure_schema(database)
    yield database
    database.close()


def make_script(db, spec: dict | None, kind: str = "carousel", with_reel: bool = True) -> dict:
    """An idea (linked to a saved post with a pack and a stored look sheet) and a carousel script holding `spec`."""
    idea = ideas_store.create_idea(db, "Then and now", extra={"match_reference": True, "carried_by": "pictures"})
    if with_reel:
        ideas_store.link_reel(db, idea, reel_node_id=add_reel(db, from_brain=True))
    script = store.create_script(db, "idea", idea_id=idea, kind=kind, city="dubai")
    store.add_script_version(db, script, spec if spec is not None else {"id": SID, "slides": []}, {}, None)
    return {"idea": idea, "script": script}


@pytest.fixture
def world(db, refs_dir):  # noqa: F811
    make_pack(refs_dir, count=2)
    look.save(db, CODE, SHEET)
    return make_script(db, picture_spec())


def queue(client, script_id: int):
    return client.post(f"/wmv/api/scripts/{script_id}/build-carousel", headers=BEARER)


def finish(client, build_id: int, status: str):
    return client.post(f"/wmv/api/builds/{build_id}/finish", json={"status": status}, headers=BEARER)


def register(client, build_id: int, **over):
    body = {"studio_id": SID, "city": "dubai", "design": "panel-grid", **over}
    return client.post(f"/wmv/api/builds/{build_id}/carousel", json=body, headers=BEARER)


def write_rendered(libdir, style: str = "panel-grid") -> None:
    folder = libdir / "carousels" / SID / "dubai" / style
    folder.mkdir(parents=True)
    for n in range(1, 5):
        (folder / f"{n:02d}.jpg").write_bytes(b"\xff\xd8\xff\xe0slide")
    (folder / "cover-a.jpg").write_bytes(b"\xff\xd8\xff\xe0cover")
    (folder.parent / "meta.json").write_text(json.dumps({"id": SID, "city": "dubai", "styles": [style], "slides": 4}))
    library.clear_carousel_cache()


def at_render(client, world) -> int:
    """A claimed render step: queued, claimed, first two slides uploaded, approved, claimed again."""
    build_id = queue(client, world["script"]).json()["id"]
    assert claim(client).status_code == 200
    storyboard(client, build_id)
    assert finish(client, build_id, "waiting_approval").status_code == 200
    approve(client, build_id)
    assert claim(client).status_code == 200
    return build_id


# ── plan ──

def test_should_plan_the_pictures_slides_and_credits_of_a_matched_script(db, world):
    plan = builds.match_plan(db, store.get_script(db, world["script"]))

    assert plan == {"studio_id": SID, "city": "dubai", "ref": CODE, "pictures": 2, "slides": 4, "credits": 4}


def test_should_charge_two_credits_per_picture(db, refs_dir):
    spec = picture_spec()
    spec["match"]["pictures"]["third"] = "x"

    plan = builds.match_plan(db, {"kind": "carousel", "draft": spec})

    assert (plan["pictures"], plan["credits"]) == (3, 6)


@pytest.mark.parametrize("script", [
    {"kind": "reel", "draft": picture_spec()},
    {"kind": "carousel", "draft": {"id": SID, "slides": []}},
    {"kind": "carousel", "draft": {"id": SID, "match": {"ref": CODE, "carried_by": "words"}}},
    {"kind": "carousel", "draft": {"id": SID, "match": {"ref": CODE, "pictures": {}}}},
    {"kind": "carousel", "draft": None}])
def test_should_plan_nothing_when_there_are_no_pictures_to_make(db, script):
    assert builds.match_plan(db, script) is None


# ── queueing ──

def test_should_queue_a_match_build_with_its_plan_in_the_view(client, world):
    res = queue(client, world["script"])

    body = res.json()
    assert res.status_code == 201
    assert (body["kind"], body["step"], body["path"], body["status"], body["design"], body["pictures"], body["city"]) == (
        "carousel", "storyboard", "match", "queued", "panel-grid", 2, "dubai")


def test_should_refuse_more_pictures_than_the_cap(client, world, monkeypatch):
    monkeypatch.setattr(config, "WMV_IMAGE_CAP", 1)

    res = queue(client, world["script"])

    assert (res.status_code, res.json()["detail"]) == (409, "The script asks for 2 pictures; the limit is 1")


def test_should_queue_exactly_at_the_cap(client, world, monkeypatch):
    monkeypatch.setattr(config, "WMV_IMAGE_CAP", 2)

    assert queue(client, world["script"]).status_code == 201


def test_should_refuse_a_second_open_build_for_the_same_script(client, world):
    queue(client, world["script"])

    assert queue(client, world["script"]).status_code == 409


def test_should_queue_again_after_the_first_build_was_cancelled(client, world):
    first = queue(client, world["script"]).json()["id"]
    client.post(f"/wmv/api/builds/{first}/cancel", headers=BEARER)

    assert queue(client, world["script"]).status_code == 201


def test_should_refuse_a_script_that_is_not_a_picture_match(client, db):
    plain = make_script(db, {"id": SID, "slides": []})

    res = queue(client, plain["script"])

    assert (res.status_code, "not a picture-led match" in res.json()["detail"]) == (400, True)


def test_should_refuse_a_reel_script(client, db):
    reel = make_script(db, picture_spec(), kind="reel")

    assert queue(client, reel["script"]).status_code == 400


def test_should_refuse_a_script_with_an_unusable_studio_id(client, db):
    bad = make_script(db, {**picture_spec(), "id": "Not A Studio Id"})

    assert queue(client, bad["script"]).status_code == 409


def test_should_refuse_an_unknown_script(client):
    assert queue(client, 9999).status_code == 404


# ── what the Mac worker claims ──

def test_should_let_the_worker_claim_a_match_build_with_everything_it_needs(client, world):
    build_id = queue(client, world["script"]).json()["id"]

    res = claim(client)

    payload = res.json()["build"]
    assert (res.status_code, payload["id"], payload["kind"], payload["step"], payload["path"]) == (200, build_id, "carousel", "storyboard", "match")
    assert payload["reference"]["shortcode"] == CODE and payload["reference"]["pictures"] == 2
    assert payload["reference"]["look"] == SHEET
    assert payload["carousel"] == {"city": "dubai", "design": "panel-grid", "round": 1, "rejections": []}
    assert payload["images"] == {"provider": config.WMV_IMAGE_PROVIDER, "cap": config.WMV_IMAGE_CAP}


def test_should_hand_over_the_spec_and_studio_id_not_a_reel_draft(client, world):
    queue(client, world["script"])

    payload = claim(client).json()["build"]

    assert payload["script"]["spec"]["match"]["ref"] == CODE and payload["script"]["studio_id"] == SID
    assert (payload["script"]["kind"], payload["piece"], payload["storyboard"]) == ("carousel", None, None)


def test_should_report_a_reference_with_no_pack_as_zero_pictures(client, db):
    bare = make_script(db, picture_spec())  # no pack in refs_dir, no stored sheet
    queue(client, bare["script"])

    reference = claim(client).json()["build"]["reference"]

    assert (reference["pictures"], reference["look"]) == (0, None)


def test_should_not_claim_a_carousel_build_on_another_path(client, db, world):
    build_id = queue(client, world["script"]).json()["id"]
    db.conn.execute("UPDATE build_requests SET path='studio' WHERE id=?", (build_id,))
    db.conn.commit()

    assert claim(client).status_code == 204


def test_should_not_count_a_carousel_render_against_the_daily_video_cap(client, world, monkeypatch):
    monkeypatch.setattr(config, "WMV_BUILD_DAILY_CAP", 0)

    assert queue(client, world["script"]).status_code == 201 and claim(client).status_code == 200


# ── storyboard, approval, render ──

def test_should_refuse_to_wait_for_approval_without_a_storyboard(client, world):
    build_id = queue(client, world["script"]).json()["id"]
    claim(client)

    assert finish(client, build_id, "waiting_approval").status_code == 409


def test_should_refuse_to_finish_a_storyboard_step_as_done(client, world):
    build_id = queue(client, world["script"]).json()["id"]
    claim(client)
    storyboard(client, build_id)

    assert finish(client, build_id, "done").status_code == 409


def test_should_wait_for_approval_after_the_first_slides_are_uploaded(client, world):
    build_id = queue(client, world["script"]).json()["id"]
    claim(client)
    storyboard(client, build_id)

    assert finish(client, build_id, "waiting_approval").status_code == 200
    view = client.get(f"/wmv/api/builds/{build_id}", headers=BEARER).json()
    assert (view["status"], view["step"], view["storyboards"][0]["option"]) == ("waiting_approval", "storyboard", "A")


def test_should_store_a_match_storyboard_with_the_match_kind(client, db, world):
    build_id = queue(client, world["script"]).json()["id"]
    claim(client)
    storyboard(client, build_id)

    kinds = [r["kind"] for r in db.conn.execute("SELECT kind FROM storyboards WHERE build_id=?", (build_id,))]

    assert kinds == [builds.MATCH_BOARD_KIND]


def test_should_not_claim_a_build_that_waits_for_approval(client, world):
    build_id = queue(client, world["script"]).json()["id"]
    claim(client)
    storyboard(client, build_id)
    finish(client, build_id, "waiting_approval")

    assert claim(client).status_code == 204


def test_should_queue_the_render_step_after_approval_with_the_picked_storyboard(client, world):
    build_id = queue(client, world["script"]).json()["id"]
    claim(client)
    storyboard(client, build_id)
    finish(client, build_id, "waiting_approval")

    view = approve(client, build_id)
    payload = claim(client).json()["build"]

    assert (view["status"], view["step"]) == ("queued", "render")
    assert (payload["step"], payload["storyboard"]["option"]) == ("render", "A")


# ── registering the carousel ──

def test_should_refuse_to_register_a_carousel_in_the_storyboard_step(client, world):
    build_id = queue(client, world["script"]).json()["id"]
    claim(client)

    assert register(client, build_id).status_code == 409


def test_should_refuse_a_carousel_that_is_not_the_one_the_build_is_for(client, world):
    build_id = at_render(client, world)

    assert register(client, build_id, studio_id="i11-other-one").status_code == 409
    assert register(client, build_id, city="bangalore").status_code == 409


def test_should_refuse_to_register_before_the_slides_are_uploaded(client, world):
    build_id = at_render(client, world)

    res = register(client, build_id)

    assert (res.status_code, res.json()["detail"]) == (409, "Upload the rendered slides before registering the carousel")


def test_should_register_the_rendered_carousel_as_a_piece_of_the_idea(client, db, world, libdir):
    build_id = at_render(client, world)
    write_rendered(libdir)

    res = register(client, build_id)

    outputs = ideas_store.get_idea(db, world["idea"])["outputs"]
    assert res.status_code == 200 and res.json()["piece_code"]
    assert [(o["kind"], o["key"], o["design"]) for o in outputs] == [("carousel", SID, "panel-grid")]


def test_should_refuse_to_finish_the_render_before_the_carousel_is_sent(client, world):
    build_id = at_render(client, world)

    res = finish(client, build_id, "done")

    assert (res.status_code, res.json()["detail"]) == (409, "Send the carousel before finishing the build")


def test_should_finish_the_build_after_the_carousel_is_registered(client, world, libdir):
    build_id = at_render(client, world)
    write_rendered(libdir)
    register(client, build_id)

    assert finish(client, build_id, "done").status_code == 200
    assert client.get(f"/wmv/api/builds/{build_id}", headers=BEARER).json()["status"] == "done"


# ── picture credits ──

def limits(client) -> dict:
    return client.get("/wmv/api/builds/limits", headers=BEARER).json()


def test_should_know_no_credits_before_the_first_picture_build(client):
    body = limits(client)

    assert (body["image_credits"], body["image_credits_low"]) == (None, False)


def test_should_save_the_credits_the_builder_reports_when_it_registers(client, world, libdir):
    build_id = at_render(client, world)
    write_rendered(libdir)

    register(client, build_id, credits_left=120)

    body = limits(client)
    assert (body["image_credits"], body["image_credits_low"]) == (120, False)
    assert (body["image_cap"], body["image_provider"]) == (config.WMV_IMAGE_CAP, config.WMV_IMAGE_PROVIDER)


def test_should_flag_credits_under_the_low_mark(client, world, libdir, monkeypatch):
    monkeypatch.setattr(config, "WMV_IMAGE_LOW_CREDITS", 60)
    build_id = at_render(client, world)
    write_rendered(libdir)

    register(client, build_id, credits_left=59.5)

    assert (limits(client)["image_credits"], limits(client)["image_credits_low"]) == (59.5, True)


def test_should_not_flag_credits_exactly_at_the_low_mark(db, monkeypatch):
    monkeypatch.setattr(config, "WMV_IMAGE_LOW_CREDITS", 60)

    builds.set_image_credits(db, 60)

    assert builds.limits_view(db)["image_credits_low"] is False


def test_should_keep_the_last_credits_when_none_are_reported(db):
    builds.set_image_credits(db, 80)
    builds.set_image_credits(db, None)

    assert builds.image_credits(db) == 80


def test_should_ignore_a_negative_credit_balance(db):
    builds.set_image_credits(db, 80)
    builds.set_image_credits(db, -1)

    assert builds.image_credits(db) == 80


def test_should_offer_the_picture_build_in_the_idea_detail(client, world):
    detail = client.get(f"/wmv/api/ideas/{world['idea']}", headers=BEARER).json()

    assert detail["scripts"][0]["match"]["pictures"] == 2 and detail["scripts"][0]["match"]["credits"] == 4
