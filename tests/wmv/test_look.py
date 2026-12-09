"""The look sheet (look.py): cleaning a model answer, the prompt, the stored sheet, and the pictures sent with a call."""
from __future__ import annotations

import pytest

from reels_kg.wmv import look, reels
from reels_kg.wmv.gemini import MediaPart

from .look_helpers import CODE, RecordingGemini, add_reel, make_pack, refs_dir  # noqa: F401


# ── clean ──

def test_should_fall_back_to_words_when_carried_by_is_unknown():
    assert look.clean({"carried_by": "vibes"})["carried_by"] == "words"


def test_should_fall_back_to_words_when_the_answer_is_not_an_object():
    result = look.clean("not a dict")

    assert (result["carried_by"], result["slides"]) == ("words", [])


@pytest.mark.parametrize("given", ["pictures", "  Pictures ", "DESIGN"])
def test_should_accept_a_known_carried_by_ignoring_case_and_spaces(given):
    assert look.clean({"carried_by": given})["carried_by"] == given.strip().lower()


def test_should_collapse_whitespace_in_strings():
    result = look.clean({"palette": "  amber \n and   magenta  "})

    assert result["palette"] == "amber and magenta"


def test_should_cut_strings_to_their_limits():
    result = look.clean({"why": "w" * 500, "picture_style": "p" * 900, "aspect": "a" * 50})

    assert (len(result["why"]), len(result["picture_style"]), len(result["aspect"])) == (300, 600, 20)


def test_should_give_empty_strings_for_missing_fields():
    result = look.clean({})

    assert (result["borrowed_style"], result["opening_line"], result["type_feel"]) == ("", "", "")


def test_should_renumber_slides_from_one_ignoring_the_models_own_numbers():
    raw = {"slides": [{"n": 7, "grid": "full", "panels": ["a"]}, {"n": 3, "grid": "grid-4", "panels": ["b"]}]}

    slides = look.clean(raw)["slides"]

    assert [(s["n"], s["grid"]) for s in slides] == [(1, "full"), (2, "grid-4")]


def test_should_drop_slides_that_are_not_objects():
    raw = {"slides": [{"grid": "full", "panels": ["a"]}, "junk", {"grid": "grid-4", "panels": ["b"]}]}

    assert [s["grid"] for s in look.clean(raw)["slides"]] == ["full", "grid-4"]


def test_should_turn_an_unknown_grid_into_other():
    assert look.clean({"slides": [{"grid": "carousel-9"}]})["slides"][0]["grid"] == "other"


def test_should_drop_blank_panels_and_cap_panels_and_text_lines():
    raw = {"slides": [{"grid": "full", "panels": ["", "  ", *[f"p{i}" for i in range(10)]],
                       "text_on_image": [f"t{i}" for i in range(12)]}]}

    slide = look.clean(raw)["slides"][0]

    assert (len(slide["panels"]), len(slide["text_on_image"]), slide["panels"][0]) == (6, 8, "p0")


def test_should_trim_panel_text_to_three_hundred_characters():
    slide = look.clean({"slides": [{"grid": "full", "panels": ["x" * 400]}]})["slides"][0]

    assert len(slide["panels"][0]) == 300


def test_should_keep_at_most_the_reference_slide_limit():
    raw = {"slides": [{"grid": "full", "panels": ["p"]} for _ in range(reels.REF_MAX_SLIDES + 5)]}

    assert len(look.clean(raw)["slides"]) == reels.REF_MAX_SLIDES


def test_should_ignore_slides_that_are_not_a_list():
    assert look.clean({"slides": {"n": 1}})["slides"] == []


# ── prompt ──

def test_should_describe_a_post_by_its_slides_in_the_prompt():
    prompt = look.build_prompt({"post_type": "carousel"}, 5)

    assert "saved Instagram post" in prompt and "its 5 slides in order" in prompt


def test_should_describe_a_reel_by_frames_and_duration():
    prompt = look.build_prompt({"post_type": "reel", "duration_seconds": 31}, 8)

    assert "saved Instagram reel" in prompt and "8 frames spread evenly over its 31 seconds" in prompt


def test_should_treat_a_node_without_post_type_as_a_reel():
    assert "saved Instagram reel" in look.build_prompt({}, 8)


def test_should_name_all_four_carried_by_values_in_the_prompt():
    prompt = look.build_prompt({}, 3)

    assert all(f"- {value}:" in prompt for value in look.CARRIED_BY)


def test_should_include_the_saved_summary_only_when_there_is_one():
    assert "its saved summary: Then and now" in look.build_prompt({"summary": "Then and now"}, 3)
    assert "saved summary" not in look.build_prompt({}, 3)


def test_should_require_carried_by_slides_and_picture_style_in_the_schema():
    schema = look.schema()

    assert schema["required"] == ["carried_by", "picture_style", "slides"]


# ── block (the sheet as prompt text) ──

def test_should_render_nothing_for_no_sheet():
    assert (look.block(None), look.block({})) == ("", "")


def test_should_render_carried_by_style_fields_and_every_slide():
    sheet = look.clean({"carried_by": "pictures", "why": "Pictures sell it.", "borrowed_style": "game cover", "palette": "amber",
                        "slides": [{"grid": "split-2", "panels": ["old", "new"], "text_on_image": ["Then", "Now"], "job": "cover"},
                                   {"grid": "full", "panels": ["one"]}]})

    text = look.block(sheet)

    assert "Carried by: pictures. Pictures sell it." in text
    assert "Borrowed style: game cover" in text and "Palette: amber" in text
    assert "- Slide 1 [split-2]: old; new | text: Then / Now | job: cover" in text
    assert "- Slide 2 [full]: one" in text


def test_should_skip_style_lines_that_are_empty():
    text = look.block(look.clean({"carried_by": "words", "slides": []}))

    assert "Borrowed style" not in text and "Palette" not in text


# ── storage ──

def test_should_store_and_read_back_a_sheet(db):
    look.save(db, CODE, {"carried_by": "design", "slides": []}, model="m", pictures=4)

    assert look.get(db, CODE) == {"carried_by": "design", "slides": []}


def test_should_return_none_for_no_shortcode_or_an_unknown_one(db):
    assert (look.get(db, None), look.get(db, ""), look.get(db, "NOPE")) == (None, None, None)


def test_should_replace_a_sheet_saved_twice(db):
    look.save(db, CODE, {"carried_by": "words"})
    look.save(db, CODE, {"carried_by": "data"})

    assert look.get(db, CODE)["carried_by"] == "data"


def test_should_forget_a_sheet(db):
    look.save(db, CODE, {"carried_by": "words"})

    look.forget(db, CODE)

    assert look.get(db, CODE) is None


def test_should_treat_a_corrupt_stored_sheet_as_missing(db):
    look.ensure_schema(db)
    db.conn.execute("INSERT INTO reel_looks(shortcode, look_json, created_at) VALUES(?, ?, 0)", (CODE, "{not json"))
    db.conn.commit()

    assert look.get(db, CODE) is None


# ── pictures ──

def test_should_pass_the_pack_in_slide_order_as_jpeg_parts(refs_dir):
    make_pack(refs_dir, count=3)

    parts = look.media_parts(CODE)

    assert [(p.mime_type, p.path.name, p.label) for p in parts] == [
        ("image/jpeg", "01.jpg", "reference 01"), ("image/jpeg", "02.jpg", "reference 02"), ("image/jpeg", "03.jpg", "reference 03")]


def test_should_keep_the_first_slides_and_the_last_when_the_pack_is_long(refs_dir):
    make_pack(refs_dir, count=15)

    names = [p.path.name for p in look.media_parts(CODE)]

    assert len(names) == look.MAX_PICTURES and names[:-1] == [f"{n:02d}.jpg" for n in range(1, 10)] and names[-1] == "15.jpg"


def test_should_find_no_pictures_without_a_pack(refs_dir):
    assert look.media_parts(CODE) == []


def test_should_ask_with_the_pictures_when_there_are_some():
    gemini = RecordingGemini({"ok": 1})
    pictures = [MediaPart(mime_type="image/jpeg", label="reference 01")]

    look.ask(gemini, "the prompt", None, "wmv_x", pictures)

    call = gemini.calls[0]
    assert (call["method"], call["parts"][0], call["parts"][1:], call["label"]) == ("multimodal", "the prompt", pictures, "wmv_x")


def test_should_ask_as_plain_text_without_pictures():
    gemini = RecordingGemini({"ok": 1})

    look.ask(gemini, "the prompt", None, "wmv_x", [])

    assert (gemini.calls[0]["method"], gemini.calls[0]["parts"]) == ("text", ["the prompt"])


# ── ensure (asked once per reference) ──

def test_should_write_the_sheet_from_the_pack_and_store_it(db, refs_dir):
    make_pack(refs_dir, count=3)
    row = db.get_node(add_reel(db))
    gemini = RecordingGemini({"carried_by": "Pictures", "picture_style": "painted", "slides": [{"grid": "full", "panels": ["a"]}]})

    sheet = look.ensure(db, row, gemini)

    call = gemini.calls[0]
    assert sheet["carried_by"] == "pictures" and look.get(db, CODE) == sheet
    assert (call["method"], call["label"], len([p for p in call["parts"] if isinstance(p, MediaPart)])) == ("multimodal", "wmv_look", 3)
    assert "its 3 slides in order" in call["prompt"]


def test_should_ask_only_once_per_reference(db, refs_dir):
    make_pack(refs_dir)
    row = db.get_node(add_reel(db))
    gemini = RecordingGemini()

    first = look.ensure(db, row, gemini)
    second = look.ensure(db, row, gemini)

    assert (first, len(gemini.calls)) == (second, 1)


def test_should_reuse_a_stored_sheet_even_when_the_pack_is_gone(db, refs_dir):
    row = db.get_node(add_reel(db))
    look.save(db, CODE, {"carried_by": "design", "slides": []})
    gemini = RecordingGemini()

    assert (look.ensure(db, row, gemini), gemini.calls) == ({"carried_by": "design", "slides": []}, [])


def test_should_give_no_sheet_and_ask_nothing_when_there_is_no_pack(db, refs_dir):
    row = db.get_node(add_reel(db))
    gemini = RecordingGemini()

    assert (look.ensure(db, row, gemini), gemini.calls) == (None, [])


def test_should_give_no_sheet_for_a_missing_node(db):
    assert look.ensure(db, None, RecordingGemini()) is None


def test_should_swallow_a_failing_call_and_store_nothing(db, refs_dir):
    make_pack(refs_dir)
    row = db.get_node(add_reel(db))

    result = look.ensure(db, row, RecordingGemini(RuntimeError("quota")))

    assert (result, look.get(db, CODE)) == (None, None)


def test_should_not_store_an_answer_without_slides(db, refs_dir):
    make_pack(refs_dir)
    row = db.get_node(add_reel(db))

    result = look.ensure(db, row, RecordingGemini({"carried_by": "pictures", "slides": []}))

    assert (result, look.get(db, CODE)) == (None, None)


def test_should_not_store_an_answer_that_is_not_json(db, refs_dir):
    make_pack(refs_dir)
    row = db.get_node(add_reel(db))

    assert look.ensure(db, row, RecordingGemini("sorry, no")) is None


def test_should_record_the_model_and_picture_count(db, refs_dir):
    make_pack(refs_dir, count=2)
    look.ensure(db, db.get_node(add_reel(db)), RecordingGemini())

    saved = db.conn.execute("SELECT model, pictures FROM reel_looks WHERE shortcode=?", (CODE,)).fetchone()

    assert (saved["model"], saved["pictures"]) == ("rec-model", 2)


# ── for_idea ──

def test_should_find_the_stored_sheet_of_an_ideas_reel(db):
    from reels_kg.wmv import ideas_store

    reel = add_reel(db)
    idea = ideas_store.create_idea(db, "An idea")
    ideas_store.link_reel(db, idea, reel_node_id=reel)
    look.save(db, CODE, {"carried_by": "pictures", "slides": []})

    assert look.for_idea(db, idea) == ({"carried_by": "pictures", "slides": []}, CODE)


def test_should_give_nothing_for_an_idea_without_a_reel(db):
    from reels_kg.wmv import ideas_store

    assert look.for_idea(db, ideas_store.create_idea(db, "Loose idea")) == (None, None)
