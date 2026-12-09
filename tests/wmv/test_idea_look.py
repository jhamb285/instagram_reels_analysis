"""Ideas made from a reference post look at it first: the look sheet reaches the match prompt, the keep-rules depend on
what carries the reference, the idea remembers `carried_by` and the job result says how many pictures the model saw."""
from __future__ import annotations

import pytest

from reels_kg.wmv import idea_jobs, ideas_store, look
from reels_kg.wmv.gemini import MediaPart

from .look_helpers import CODE, IDEA_ANSWER, RecordingGemini, add_analysed_post, make_pack, refs_dir  # noqa: F401

SHEET = {"carried_by": "pictures", "why": "Every slide is a grid.", "borrowed_style": "a video game's cover art",
         "picture_style": "Painted poster art.", "palette": "amber and magenta", "type_feel": "chunky", "aspect": "1:1",
         "opening_line": "Then vs now",
         "slides": [{"n": 1, "grid": "split-2", "panels": ["old skyline", "new skyline"], "text_on_image": ["Then", "Now"], "job": "cover"}]}


def run(db, node: int, gemini: RecordingGemini, **payload) -> dict:
    return idea_jobs.run_idea_from_node(db, {"reel_node_id": node, "content_type": "carousel", "city": "dubai", **payload}, gemini=gemini)


def gemini_for(look_answer: dict | None = None) -> RecordingGemini:
    return RecordingGemini(look_answer or SHEET, by_label={"wmv_idea_from_node": IDEA_ANSWER})


# ── carried_rules ──

def test_should_demand_the_same_picture_format_for_a_picture_led_reference():
    rules = " ".join(idea_jobs.carried_rules({"carried_by": "pictures"}, "Dubai"))

    assert "CARRIED BY ITS PICTURES" in rules and "A version made of text slides is a failure" in rules and "Dubai going-out moment" in rules


def test_should_keep_the_layout_for_a_design_led_reference():
    rules = " ".join(idea_jobs.carried_rules({"carried_by": "design"}, "Dubai"))

    assert "CARRIED BY ITS DESIGN" in rules and "CARRIED BY ITS PICTURES" not in rules


def test_should_keep_the_slide_plan_for_a_words_led_reference():
    rules = " ".join(idea_jobs.carried_rules({"carried_by": "words"}, "Dubai"))

    assert "carried by its words" in rules


@pytest.mark.parametrize("sheet", [None, {}, {"carried_by": "data"}, {"carried_by": "other"}])
def test_should_add_no_carried_rules_for_data_or_an_unseen_reference(sheet):
    assert idea_jobs.carried_rules(sheet, "Dubai") == []


# ── the match prompt ──

def test_should_put_the_look_sheet_and_the_pictures_note_into_the_match_prompt(db):
    row = db.get_node(add_analysed_post(db))

    prompt, _ = idea_jobs.build_match_prompt(db, row, "carousel", "dubai", SHEET)

    assert idea_jobs.PICTURES_SHOWN in prompt and "Slide 1 [split-2]: old skyline; new skyline" in prompt
    assert "Borrowed style: a video game's cover art" in prompt


def test_should_leave_the_look_out_of_the_match_prompt_when_there_is_no_sheet(db):
    row = db.get_node(add_analysed_post(db))

    prompt, _ = idea_jobs.build_match_prompt(db, row, "carousel", "dubai", None)

    assert idea_jobs.PICTURES_SHOWN not in prompt and "What the reference looks like" not in prompt and "THE SAME FORMAT" in prompt


def test_should_change_the_keep_rules_with_what_carries_the_reference(db):
    row = db.get_node(add_analysed_post(db))

    prompts = {c: idea_jobs.build_match_prompt(db, row, "carousel", "dubai", {**SHEET, "carried_by": c})[0]
               for c in ("pictures", "design", "words", "data")}

    assert "CARRIED BY ITS PICTURES" in prompts["pictures"] and "CARRIED BY ITS PICTURES" not in prompts["design"]
    assert "CARRIED BY ITS DESIGN" in prompts["design"] and "carried by its words" in prompts["words"]
    assert all(t not in prompts["data"] for t in ("CARRIED BY ITS PICTURES", "CARRIED BY ITS DESIGN", "carried by its words"))


def test_should_not_use_the_sheet_when_the_format_is_not_kept(db):
    row = db.get_node(add_analysed_post(db))

    prompt, _ = idea_jobs.build_node_prompt(db, row, "carousel", "dubai", match=False, sheet=SHEET)

    assert "What the reference looks like" not in prompt and "pattern only" in prompt


# ── the job ──

def test_should_look_then_write_the_idea_with_the_pictures_and_report_them(db, refs_dir):
    make_pack(refs_dir, count=3)
    node = add_analysed_post(db)
    gemini = gemini_for()

    result = run(db, node, gemini)

    idea_call = next(c for c in gemini.calls if c["label"] == "wmv_idea_from_node")
    assert [c["label"] for c in gemini.calls] == ["wmv_look", "wmv_idea_from_node"]
    assert len([p for p in idea_call["parts"] if isinstance(p, MediaPart)]) == 3
    assert (result["saw_pictures"], result["carried_by"], result["match"]) == (3, "pictures", True)
    assert "Slide 1 [split-2]" in idea_call["prompt"]


def test_should_store_carried_by_on_the_idea(db, refs_dir):
    make_pack(refs_dir)
    result = run(db, add_analysed_post(db), gemini_for())

    idea = ideas_store.get_idea(db, result["idea_id"])

    assert (idea["extra"]["match_reference"], idea["extra"]["carried_by"]) == (True, "pictures")


def test_should_remember_the_sheet_so_a_second_idea_does_not_look_again(db, refs_dir):
    make_pack(refs_dir)
    node = add_analysed_post(db)
    gemini = gemini_for()

    run(db, node, gemini)
    run(db, node, gemini)

    assert [c["label"] for c in gemini.calls].count("wmv_look") == 1 and look.get(db, CODE)["carried_by"] == "pictures"


def test_should_write_from_text_alone_when_the_reference_has_no_pack(db, refs_dir):
    node = add_analysed_post(db)
    gemini = gemini_for()

    result = run(db, node, gemini)

    assert [c["method"] for c in gemini.calls] == ["text"]
    assert (result["saw_pictures"], result["carried_by"], result["match"]) == (0, "", True)
    assert "carried_by" not in ideas_store.get_idea(db, result["idea_id"])["extra"]


def test_should_not_look_at_all_when_the_format_is_not_kept(db, refs_dir):
    make_pack(refs_dir)
    gemini = gemini_for()

    result = run(db, add_analysed_post(db), gemini, match=False)

    assert ([c["label"] for c in gemini.calls], result["saw_pictures"], result["carried_by"]) == (["wmv_idea_from_node"], 0, "")


def test_should_report_a_design_led_reference(db, refs_dir):
    make_pack(refs_dir)

    result = run(db, add_analysed_post(db), gemini_for({**SHEET, "carried_by": "design"}))

    assert result["carried_by"] == "design" and ideas_store.get_idea(db, result["idea_id"])["extra"]["carried_by"] == "design"


def test_should_still_write_the_idea_when_the_look_call_fails(db, refs_dir):
    make_pack(refs_dir)
    gemini = RecordingGemini(by_label={"wmv_look": RuntimeError("quota"), "wmv_idea_from_node": IDEA_ANSWER})

    result = run(db, add_analysed_post(db), gemini)

    assert (result["carried_by"], result["saw_pictures"], result["hooks"]) == ("", 3, 3)
