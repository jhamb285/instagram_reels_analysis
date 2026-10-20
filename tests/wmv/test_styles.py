"""Style pick: Gemini (mocked) with validation, and the deterministic mood-tag fallback."""
from __future__ import annotations

from reels_kg.wmv import styles

from .content_helpers import FakeGemini, clean_script


def test_catalogue_has_17_styles_with_examples():
    cat = styles.catalogue()
    assert len(cat) == 17 and sum(len(s.examples) for s in cat) >= 55
    assert {"voxA", "maxtype", "win95"} <= {s.id for s in cat}


def test_gemini_pick_is_validated_and_plan_sanitized():
    gemini = FakeGemini(style_responses=[{"style_id": "win95", "reason": "deadpan roast", "scene_plan": [
        {"line_idx": 0, "style_component": "error dialog", "reuse_example": "not-a-real-file.mp4"},
        {"line_idx": 1, "style_component": "glitch wall", "reuse_example": ""},
        {"line_idx": 99, "style_component": "x", "reuse_example": ""}, "junk"]}])
    pick = styles.pick_style(clean_script(), gemini)
    win95 = next(s for s in styles.catalogue() if s.id == "win95")
    assert pick.source == "gemini" and pick.style_id == "win95" and len(pick.scene_plan) == 6
    assert pick.scene_plan[0]["style_component"] == "error dialog"
    assert pick.scene_plan[0]["reuse_example"] in win95.example_files()  # invalid file replaced
    assert pick.scene_plan[1]["reuse_example"] == "" and pick.cost_usd > 0
    assert "Style catalogue" in gemini.prompts[0] and "voxA" in gemini.prompts[0]


def test_unknown_style_id_falls_back():
    pick = styles.pick_style(clean_script(), FakeGemini(style_responses=[{"style_id": "nope", "scene_plan": []}]))
    assert pick.source == "fallback" and pick.errors and "unknown style_id" in pick.errors[0]


def test_model_error_falls_back():
    pick = styles.pick_style(clean_script(), FakeGemini(style_responses=[RuntimeError("503")]))
    assert pick.source == "fallback" and pick.style_id in {s.id for s in styles.catalogue()}
    assert "RuntimeError" in pick.reason


def test_unparseable_answer_falls_back():
    assert styles.pick_style(clean_script(), FakeGemini(style_responses=["not json"])).source == "fallback"


def test_no_model_uses_fallback():
    assert styles.pick_style(clean_script(), None).source == "fallback"


def test_fallback_is_deterministic_and_vox_for_explainers():
    a, b = styles.fallback_pick(clean_script()), styles.fallback_pick(clean_script())
    assert a.style_id == b.style_id == "voxA" and a.scene_plan == b.scene_plan
    assert [s["beat"] for s in a.scene_plan] == ["hook", "spiral", "turn", "spiral", "product", "resolve"]


def test_fallback_follows_mood_tags():
    roast = {"conceptTitle": "Error: no plan", "lines": [{"say": "Error. Nothing. Zero plans. idk."}] * 5,
             "hooks": {"a": {"say": "Still scrolling? Again? Seriously."}}}
    pick = styles.fallback_pick(roast)
    assert "deadpan" in next(s for s in styles.catalogue() if s.id == pick.style_id).mood_tags


def test_scene_plan_uses_hook_examples_for_the_hook_line():
    maxtype = next(s for s in styles.catalogue() if s.id == "maxtype")
    plan = styles.scene_plan_for(maxtype, clean_script())
    assert plan[0]["reuse_example"] in maxtype.example_files("hook")
    assert plan[-1]["style_component"].endswith("wheresmyvibe.com")


def test_catalogue_json_shape():
    first = styles.catalogue_json()[0]
    assert set(first) == {"id", "name", "sub", "description", "mood_tags", "beat_affinities", "recipe", "examples"}
