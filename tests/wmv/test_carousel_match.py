"""Carousels made from a reference post: the writer's rules by what carries it, the server-owned `match` stamp, and the
spec validator for picture panels and `match.pictures`."""
from __future__ import annotations

import copy
import json

import pytest

from reels_kg.wmv import carousel_spec, carousel_writer as cw, config, ideas_store, live_events, look, store
from reels_kg.wmv.gemini import MediaPart
from reels_kg.wmv.mock_providers import mock_carousel_spec

from .look_helpers import BRIEF_NEW, BRIEF_OLD, CODE, SID, RecordingGemini, add_reel, make_pack, picture_spec, refs_dir  # noqa: F401

def problems(spec: dict) -> list[str]:
    return carousel_spec.validate(spec, "dubai")


def inp(**kw) -> cw.CarouselInput:
    base = dict(idea_block="idea", city="dubai", studio_id=SID, series="I")
    return cw.CarouselInput(**{**base, **kw})


# ── match_rules ──

@pytest.mark.parametrize("carried,marker", [("pictures", "PICTURE format"), ("design", "keeps its reference post's DESIGN"),
                                            ("words", "carried by its words")])
def test_should_pick_the_rules_for_what_carries_the_reference(carried, marker):
    assert marker in cw.match_rules(carried, CODE, "dubai", SID)


@pytest.mark.parametrize("carried", ["data", "", "nonsense"])
def test_should_keep_the_dated_guide_rules_for_data_and_unseen_references(carried):
    rules = cw.match_rules(carried, CODE, "dubai", SID)

    assert "Keep the reference's slide plan, in its order" in rules and "PICTURE format" not in rules


@pytest.mark.parametrize("carried", ["pictures", "design", "words", "data"])
def test_should_leave_no_placeholder_unfilled(carried):
    rules = cw.match_rules(carried, CODE, "bangalore", SID)

    assert not any(token in rules for token in ("{ref}", "{id}", "{city}", "{cap}", "{looks}"))


def test_should_fill_in_the_reference_city_id_and_picture_cap(monkeypatch):
    monkeypatch.setattr(config, "WMV_IMAGE_CAP", 7)

    rules = cw.match_rules("pictures", CODE, "bangalore", SID)

    assert f'"ref": "{CODE}"' in rules and f"match/{SID}/img/" in rules and "at most 7 keys" in rules and "Bangalore going-out" in rules


def test_should_list_the_design_looks_in_the_design_rules():
    rules = cw.match_rules("design", CODE, "dubai", SID)

    assert all(f"- {slug}:" in rules for slug in cw.DESIGN_LOOKS)


def test_should_tell_a_picture_match_to_use_the_panel_grid_style():
    assert '"styles": ["panel-grid", "type-led"]' in cw.match_rules("pictures", CODE, "dubai", SID)


# ── normalise: the server owns `match` ──

def test_should_stamp_the_servers_ref_and_carried_by_over_the_models():
    raw = picture_spec(match={"ref": "MODELGUESS", "carried_by": "words", "pictures": {"old": BRIEF_OLD}})

    spec = cw.normalise(raw, inp(match_ref=CODE, carried_by="pictures"))

    assert (spec["match"]["ref"], spec["match"]["carried_by"], spec["match"]["pictures"]) == (CODE, "pictures", {"old": BRIEF_OLD})


def test_should_add_a_match_block_when_the_model_forgot_it():
    raw = picture_spec()
    del raw["match"]

    assert cw.normalise(raw, inp(match_ref=CODE, carried_by="design"))["match"] == {"ref": CODE, "carried_by": "design"}


def test_should_make_panel_grid_the_first_style_of_a_pictures_match():
    spec = cw.normalise(picture_spec(styles=["chat", "marker"]), inp(match_ref=CODE, carried_by="pictures"))

    assert spec["styles"] == ["panel-grid", "chat"]


def test_should_not_repeat_panel_grid_in_the_styles():
    spec = cw.normalise(picture_spec(styles=["panel-grid", "map"]), inp(match_ref=CODE, carried_by="pictures"))

    assert spec["styles"] == ["panel-grid", "map"]


def test_should_default_the_second_style_to_type_led():
    assert cw.normalise(picture_spec(styles=["panel-grid"]), inp(match_ref=CODE, carried_by="pictures"))["styles"] == ["panel-grid", "type-led"]


def test_should_leave_the_styles_of_a_design_match_alone():
    spec = cw.normalise(picture_spec(styles=["night-flyer", "chat"]), inp(match_ref=CODE, carried_by="design"))

    assert spec["styles"] == ["night-flyer", "chat"]


@pytest.mark.parametrize("kw", [{}, {"match_ref": CODE}, {"carried_by": "pictures"}, {"match_ref": CODE, "carried_by": "data"}])
def test_should_not_stamp_match_without_a_ref_or_with_a_data_reference(kw):
    raw = picture_spec()
    del raw["match"]

    assert "match" not in cw.normalise(raw, inp(**kw))


def test_should_pin_id_series_and_city_from_the_server():
    spec = cw.normalise(picture_spec(id="zzz", series="Z", city="bangalore"), inp(match_ref=CODE, carried_by="pictures"))

    assert (spec["id"], spec["series"], spec["city"]) == (SID, "I", "dubai")


def test_should_validate_a_normalised_picture_spec_with_no_problems():
    spec = cw.normalise(picture_spec(styles=["chat", "marker"]), inp(match_ref=CODE, carried_by="pictures"))

    assert problems(spec) == []


# ── the prompt ──

def test_should_tell_the_model_it_is_shown_the_pictures_only_when_it_is():
    assert cw.idea_jobs.PICTURES_SHOWN in cw.build_prompt(inp(pictures=[MediaPart(mime_type="image/jpeg")]))
    assert cw.idea_jobs.PICTURES_SHOWN not in cw.build_prompt(inp())


def test_should_put_the_match_block_in_the_prompt():
    assert "MATCH-BLOCK-TEXT" in cw.build_prompt(inp(match_block="MATCH-BLOCK-TEXT"))


def test_should_send_the_reference_pictures_with_the_script_call():
    gemini = RecordingGemini(picture_spec())
    pictures = [MediaPart(mime_type="image/jpeg", label="reference 01")]

    result = cw.generate_spec(inp(match_ref=CODE, carried_by="pictures", pictures=pictures), gemini)

    call = gemini.calls[0]
    assert (call["method"], call["label"], call["parts"][1:]) == ("multimodal", "wmv_carousel", pictures)
    assert (result.problems, result.spec["match"]["ref"]) == ([], CODE)


def test_should_write_as_plain_text_when_no_pictures_are_given():
    gemini = RecordingGemini(mock_carousel_spec(SID, "dubai"))

    cw.generate_spec(inp(), gemini)

    assert gemini.calls[0]["method"] == "text"


# ── _match_parts: what the idea adds to the script prompt ──

@pytest.fixture
def idea_of_reel(db, refs_dir):  # noqa: F811
    """An idea (keeps its reference's format) linked to a saved post whose pack is on disk."""
    store.ensure_schema(db)
    make_pack(refs_dir, count=2)
    reel = add_reel(db, from_brain=True)

    def make(extra: dict | None = None) -> dict:
        idea = ideas_store.create_idea(db, "Then and now", extra={"match_reference": True, **(extra or {})})
        ideas_store.link_reel(db, idea, reel_node_id=reel)
        return ideas_store.get_idea(db, idea)

    return make


@pytest.fixture
def events(monkeypatch):
    monkeypatch.setattr(live_events, "events_block", lambda city: "## Real events\nFRIDAY-EVENT-LIST")


def test_should_give_nothing_for_an_idea_that_does_not_keep_a_format(db, idea_of_reel):
    idea = ideas_store.get_idea(db, ideas_store.create_idea(db, "Plain idea"))

    assert cw._match_parts(db, idea, "dubai", SID) == {"block": "", "ref": "", "carried_by": "", "pictures": []}  # noqa: SLF001


def test_should_give_nothing_when_the_idea_has_no_reel(db):
    store.ensure_schema(db)
    idea = ideas_store.get_idea(db, ideas_store.create_idea(db, "No reel", extra={"match_reference": True}))

    assert cw._match_parts(db, idea, "dubai", SID)["block"] == ""  # noqa: SLF001


def test_should_use_the_stored_sheet_for_rules_ref_and_pictures(db, idea_of_reel, events):
    look.save(db, CODE, {"carried_by": "pictures", "picture_style": "painted", "slides": [{"n": 1, "grid": "full", "panels": ["x"]}]})

    parts = cw._match_parts(db, idea_of_reel(), "dubai", SID)  # noqa: SLF001

    assert (parts["ref"], parts["carried_by"], len(parts["pictures"])) == (CODE, "pictures", 2)
    assert "PICTURE format" in parts["block"] and "Slide 1 [full]: x" in parts["block"] and "FRIDAY-EVENT-LIST" not in parts["block"]


def test_should_look_at_the_pack_when_no_sheet_is_stored_yet(db, idea_of_reel, events):
    gemini = RecordingGemini()

    parts = cw._match_parts(db, idea_of_reel(), "dubai", SID, gemini)  # noqa: SLF001

    assert (gemini.calls[0]["label"], parts["carried_by"], parts["ref"]) == ("wmv_look", "pictures", CODE)


def test_should_add_the_real_events_only_for_a_data_reference(db, idea_of_reel, events):
    look.save(db, CODE, {"carried_by": "data", "slides": [{"n": 1, "grid": "other", "panels": []}]})

    parts = cw._match_parts(db, idea_of_reel(), "dubai", SID)  # noqa: SLF001

    assert "FRIDAY-EVENT-LIST" in parts["block"] and "PICTURE format" not in parts["block"]
    assert parts["carried_by"] == "data"


def test_should_fall_back_to_the_guide_rules_and_no_ref_when_the_reference_was_never_seen(db, refs_dir, events):
    store.ensure_schema(db)
    reel = add_reel(db, from_brain=True)  # no pack on disk
    idea = ideas_store.create_idea(db, "Unseen", extra={"match_reference": True})
    ideas_store.link_reel(db, idea, reel_node_id=reel)

    parts = cw._match_parts(db, ideas_store.get_idea(db, idea), "dubai", SID, RecordingGemini())  # noqa: SLF001

    assert (parts["ref"], parts["carried_by"], parts["pictures"]) == ("", "", [])
    assert "Keep the reference's slide plan" in parts["block"] and "FRIDAY-EVENT-LIST" in parts["block"]


def test_should_say_the_event_list_is_missing_when_it_cannot_be_read(db, refs_dir, monkeypatch):
    store.ensure_schema(db)
    monkeypatch.setattr(live_events, "events_block", lambda city: "")
    reel = add_reel(db, from_brain=True)
    idea = ideas_store.create_idea(db, "Unseen", extra={"match_reference": True})
    ideas_store.link_reel(db, idea, reel_node_id=reel)

    block = cw._match_parts(db, ideas_store.get_idea(db, idea), "dubai", SID)["block"]  # noqa: SLF001

    assert "could not be read just now" in block


# ── the whole job ──

def test_should_write_a_picture_spec_for_a_picture_led_idea_and_report_it(db, idea_of_reel, events):
    look.save(db, CODE, {"carried_by": "pictures", "picture_style": "painted", "slides": [{"n": 1, "grid": "full", "panels": ["x"]}]})
    idea = idea_of_reel({"carried_by": "pictures"})
    script = store.create_script(db, "idea", idea_id=idea["id"], kind="carousel", city="dubai")
    gemini = RecordingGemini(picture_spec(styles=["chat", "marker"]))

    result = cw.run_carousel_job(db, {"script_id": script}, gemini)

    saved = json.loads(db.conn.execute("SELECT draft_json FROM scripts WHERE id=?", (script,)).fetchone()["draft_json"])
    assert (result["carried_by"], result["pictures"], result["passed"]) == ("pictures", 2, True)
    assert (saved["match"]["ref"], saved["styles"][0], saved["id"]) == (CODE, "panel-grid", result["studio_id"])
    assert gemini.calls[0]["method"] == "multimodal"


# ── the validator: picture panels and match ──

def test_should_accept_a_picture_led_spec():
    assert problems(picture_spec()) == []


def test_should_list_picture_keys_in_first_use_order_without_repeats():
    assert carousel_spec.picture_keys(picture_spec()) == ["old", "new"]


@pytest.mark.parametrize("spec", [None, "x", {}, {"slides": "nope"}, {"slides": [None, {"panels": "x"}, {"panels": {"items": "x"}}]}])
def test_should_find_no_picture_keys_in_odd_specs(spec):
    assert carousel_spec.picture_keys(spec) == []


def test_should_only_count_jpg_panel_images_as_picture_keys():
    spec = {"slides": [{"panels": {"items": [{"image": "a/img/one.png"}, {"image": "a/img/two.jpg"}, "junk"]}}]}

    assert carousel_spec.picture_keys(spec) == ["two"]


def test_should_recognise_a_matched_spec():
    assert (carousel_spec.is_matched(picture_spec()), carousel_spec.is_matched(mock_carousel_spec(SID, "dubai"))) == (True, False)


def test_should_refuse_an_unknown_carried_by():
    spec = picture_spec()
    spec["match"]["carried_by"] = "vibes"

    assert any("$.match.carried_by" in p for p in problems(spec))


def test_should_refuse_a_match_without_a_ref():
    spec = picture_spec()
    del spec["match"]["ref"]

    assert any("$.match.ref" in p for p in problems(spec))


def test_should_refuse_a_match_that_is_not_an_object():
    assert any("$.match" in p for p in problems(picture_spec(match="POST1")))


def test_should_refuse_more_pictures_than_the_cap(monkeypatch):
    monkeypatch.setattr(config, "WMV_IMAGE_CAP", 1)

    assert any("2 pictures; the limit is 1" in p for p in problems(picture_spec()))


def test_should_accept_exactly_the_cap(monkeypatch):
    monkeypatch.setattr(config, "WMV_IMAGE_CAP", 2)

    assert problems(picture_spec()) == []


def test_should_refuse_a_panel_picture_that_has_no_brief():
    spec = picture_spec()
    del spec["match"]["pictures"]["new"]

    assert any("$.match.pictures.new" in p and "no brief" in p for p in problems(spec))


def test_should_refuse_a_brief_no_panel_uses():
    spec = picture_spec()
    spec["match"]["pictures"]["spare"] = BRIEF_OLD

    assert any("$.match.pictures.spare" in p and "no panel uses" in p for p in problems(spec))


def test_should_refuse_a_picture_led_spec_without_panels():
    spec = picture_spec()
    for slide in spec["slides"]:
        slide.pop("panels")

    assert any('needs "panels"' in p for p in problems(spec))


def test_should_refuse_a_picture_led_spec_without_briefs():
    spec = picture_spec()
    del spec["match"]["pictures"]

    assert any("$.match.pictures" in p and "required" in p for p in problems(spec))


def test_should_refuse_a_bad_picture_key():
    spec = picture_spec()
    spec["match"]["pictures"]["Old_Key"] = spec["match"]["pictures"].pop("old")

    assert any("lowercase letters, digits and hyphens" in p for p in problems(spec))


@pytest.mark.parametrize("brief", ["too short", " ".join(["word"] * 120)])
def test_should_refuse_a_brief_with_too_few_or_too_many_words(brief):
    spec = picture_spec()
    spec["match"]["pictures"]["old"] = brief

    assert any("$.match.pictures.old" in p and "words" in p for p in problems(spec))


def test_should_accept_a_design_match_without_pictures():
    spec = picture_spec(match={"ref": CODE, "carried_by": "design"})
    for slide in spec["slides"]:
        slide.pop("panels")

    assert problems(spec) == []


def test_should_refuse_a_grid_with_the_wrong_number_of_items():
    spec = picture_spec()
    spec["slides"][1]["panels"]["grid"] = "grid-4"

    assert any("$.slides[1].panels.items" in p for p in problems(spec))


def test_should_refuse_an_unknown_grid():
    spec = picture_spec()
    spec["slides"][1]["panels"]["grid"] = "grid-9"

    assert any("$.slides[1].panels.grid" in p for p in problems(spec))


@pytest.mark.parametrize("image", ["../../etc/passwd.jpg", "match/x/img/a b.jpg", "match/x/img/a.gif", 5])
def test_should_refuse_a_panel_image_that_is_not_a_safe_picture_path(image):
    spec = picture_spec()
    spec["slides"][1]["panels"]["items"][0]["image"] = image

    assert any("$.slides[1].panels.items[0].image" in p for p in problems(spec))


def test_should_refuse_an_unknown_banner_tone():
    spec = picture_spec()
    spec["slides"][1]["panels"]["items"][0]["banner"] = {"text": "Pass", "tone": "shiny"}

    assert any("banner.tone" in p for p in problems(spec))


def test_should_refuse_a_long_overlay_label():
    spec = picture_spec()
    spec["slides"][1]["panels"]["items"][0]["label"] = " ".join(["word"] * 9)

    assert any(".label" in p for p in problems(spec))


@pytest.mark.parametrize("count,ok", [(2, False), (3, True), (20, True), (21, False)])
def test_should_limit_a_matched_carousel_to_three_to_twenty_slides(count, ok):
    spec = picture_spec()
    inner = spec["slides"][1]
    spec["slides"] = [spec["slides"][0], *[copy.deepcopy(inner) for _ in range(count - 2)], spec["slides"][-1]]
    spec["alt"] = ["x"] * count

    assert any("matched carousels have 3-20 slides" in p for p in problems(spec)) is (not ok)


def test_should_require_a_matched_carousel_to_start_with_cover_and_end_with_close():
    spec = picture_spec()
    spec["slides"][0]["layout"] = "type"
    spec["slides"][0].update(headline="Hello there", body="x")

    assert any('slide 1 must be "cover"' in p for p in problems(spec))


def test_should_not_ask_a_matched_carousel_for_stake_and_recap():
    assert not any("stake" in p or "recap" in p for p in problems(picture_spec()))
