"""Posting what was made from an idea: the caption built from its script, post status on idea outputs and the
Library wall, and the idea's move to stage posted (Graph API mocked as in test_publish)."""
from __future__ import annotations

import pytest

from reels_kg.wmv import config, idea_caption, ideas_store, library, publish, store
from reels_kg.wmv.db import WMVDB

from .test_publish import FakeMeta, MEDIA_ID, PERMALINK, db, meta  # noqa: F401

DUBAI = "WMV_Vox2_friday_dubai.mp4"
BANGALORE = "WMV_Vox2_friday_bangalore.mp4"
TAGS = ["dubai", "dubaievents", "thingstodoindubai", "dubainightlife", "weekend"]
DRAFT = {"caption": "Friday in {{city}} is quiet. {{city_weekend_events}} things are on this weekend.\nwheresmyvibe.com",
         "hashtags": TAGS, "hooks": {"a": {"say": "Hello."}}, "lines": [{"say": "Line."}]}


@pytest.fixture
def world(meta: FakeMeta, db: WMVDB) -> dict:  # noqa: ARG001
    for name in (DUBAI, BANGALORE):
        (config.WMV_LIBRARY_DIR / name).write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"v" * 400)
    store.ensure_schema(db)
    idea = ideas_store.create_idea(db, "Busiest night", pitch="Friday loses.", pillar="Curiosity Gap",
                                   emotion="curiosity", format="vox", storyline="myth bust")
    script = store.create_script(db, "idea", idea_id=idea, city="dubai")
    store.add_script_version(db, script, DRAFT, {}, "voxA")
    library.register_video(db, idea, DUBAI, "dubai", script)
    library.register_video(db, idea, BANGALORE, "bangalore", script)
    return {"idea": idea, "script": script}


def _video(db: WMVDB, name: str) -> dict:
    return next(v for v in library.wall(db)["videos"] if v["file"] == name)


# ── Caption ──

def test_should_fill_the_city_and_append_hashtags() -> None:
    caption = idea_caption.build_caption({**DRAFT, "caption": "Quiet in {{city}}.", "hashtags": ["dubai", "#weekend"]},
                                         "dubai", "dubai")
    assert caption == "Quiet in Dubai.\n\n#dubai #weekend"


def test_should_swap_the_script_city_in_tags_for_the_other_city() -> None:
    tags = idea_caption.swap_city_tags(TAGS, "dubai", "bangalore")
    assert tags == ["bangalore", "bangaloreevents", "thingstodoinbangalore", "bangalorenightlife", "weekend"]


def test_should_leave_tags_alone_when_the_city_is_the_same() -> None:
    assert idea_caption.swap_city_tags(TAGS, "dubai", "dubai") == TAGS


def test_should_drop_a_sentence_with_an_unfilled_token_and_never_leave_braces() -> None:
    caption = idea_caption.build_caption(DRAFT | {"caption": "Quiet in {{city}}. {{city_weekend_events}} things on."},
                                         "bangalore", "dubai")
    assert "{{" not in caption and "}}" not in caption and "things on" not in caption
    assert caption.startswith("Quiet in Bangalore.")


def test_should_use_the_script_city_when_the_output_has_none() -> None:
    assert idea_caption.build_caption({"caption": "Hi {{city}}.", "hashtags": []}, "", "dubai") == "Hi Dubai."


def test_should_return_nothing_when_no_sentence_survives() -> None:
    assert idea_caption.build_caption({"caption": "{{city_venues_live}} venues.", "hashtags": ["a"]}, "dubai") == ""


def test_should_give_wall_items_a_caption_that_passes_the_post_check(world: dict, db: WMVDB) -> None:  # noqa: ARG001
    dubai, bangalore = _video(db, DUBAI)["caption"], _video(db, BANGALORE)["caption"]
    assert publish.check_caption(dubai) and publish.check_caption(bangalore)
    assert "Friday in Dubai is quiet." in dubai and "#dubainightlife" in dubai
    assert "Friday in Bangalore is quiet." in bangalore and "#bangaloreevents" in bangalore
    assert "#dubai" not in bangalore and "{{" not in bangalore and "things are on" not in bangalore


def test_should_prefer_a_saved_caption_override_on_the_wall(world: dict, db: WMVDB) -> None:  # noqa: ARG001
    library.ensure_notes_schema(db)
    db.conn.execute("INSERT INTO library_notes(file, text, updated_at) VALUES(?,?,0)",
                    (library.override_key("caption", DUBAI), "My own words."))
    db.conn.commit()
    assert _video(db, DUBAI)["caption"] == "My own words."


# ── Post status and stage ──

def _post(db: WMVDB, name: str) -> dict:
    return publish.start_post(db, "video", name, _video(db, name)["caption"], title="Friday")


def test_should_label_the_video_source_not_a_resolution(world: dict, db: WMVDB) -> None:  # noqa: ARG001
    assert _post(db, DUBAI)["quality"] == "library copy"


def test_should_carry_no_post_before_posting(world: dict, db: WMVDB) -> None:
    outputs = ideas_store.get_idea(db, world["idea"])["outputs"]
    assert [o["post"] for o in outputs] == [None, None]


def test_should_move_the_idea_to_posted_and_show_the_permalink(world: dict, db: WMVDB) -> None:
    _post(db, DUBAI)
    idea = ideas_store.get_idea(db, world["idea"])
    posts = {o["key"]: o["post"] for o in idea["outputs"]}
    assert (idea["stage"], posts[DUBAI]["status"], posts[DUBAI]["permalink"], posts[BANGALORE]) == (
        "posted", "published", PERMALINK, None)
    assert _video(db, DUBAI)["post"]["permalink"] == PERMALINK


def test_should_not_demote_a_posted_idea_when_the_stage_is_refreshed(world: dict, db: WMVDB) -> None:
    _post(db, DUBAI)
    assert ideas_store.refresh_stage(db, world["idea"]) == "posted"


def test_should_leave_the_stage_at_made_when_the_post_fails(world: dict, db: WMVDB, meta: FakeMeta) -> None:
    meta.fail_publish = "Meta says no"
    result = _post(db, DUBAI)
    idea = ideas_store.get_idea(db, world["idea"])
    assert (result["status"], idea["stage"], idea["outputs"][0]["post"]["status"]) == ("failed", "made", "failed")
