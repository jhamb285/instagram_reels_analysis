"""Writer port: prompt, schema, normalizer, guardrail retries with a mocked LLM, and the job."""
from __future__ import annotations

import json
import re

import pytest

from reels_kg.wmv import config, store, writer
from reels_kg.wmv.writer import ScriptParseError, WriterInput

from .content_helpers import FakeGemini, cdb, clean_script, raw_blueprint, script_with  # noqa: F401


def blueprint_dict() -> dict:
    from reels_kg.wmv.blueprint import normalize_blueprint

    return normalize_blueprint(raw_blueprint(), duration_seconds=31.5).model_dump()


def ref_input() -> WriterInput:
    bp = blueprint_dict()
    return WriterInput(blueprint=bp, source_transcript=bp["transcript"]["full"], source_caption="pasta #pasta",
                       source_username="pastaqueen", source_full_name="Pasta Queen")


# ── prompt ──

def test_prompt_has_structure_brand_rules_and_banned_phrases():
    prompt = writer.build_script_prompt(ref_input())
    assert "## Structural blueprint to reuse" in prompt and "Template: Guess question about a count" in prompt
    assert "WMV brand profile" in prompt and "Tonight is allowed." in prompt and "wheresmyvibe.com" in prompt
    assert '"Guess how many pasta shapes the average kitchen owns."' in prompt  # source hook banned
    assert "Do NOT copy from the source: The pasta-shape count" in prompt
    assert "{{city_venues_scanned}}" in prompt and "Mode: FACELESS" in prompt


def test_prompt_has_no_kashify_strings():
    prompt = writer.build_script_prompt(ref_input())
    assert "Kashify" not in prompt and "KASHIFY_LINK" not in prompt and "persona's OWN offer" not in prompt


def test_prompt_from_brief_idea_and_feedback():
    brief = writer.build_script_prompt(WriterInput(brief="the group chat that never decides", city="bangalore"),
                                       feedback="Remove download")
    assert "## Brief from Arpit" in brief and "City: Bangalore" in brief and "Fix from the last attempt: Remove download" in brief
    assert "Structural blueprint" not in brief
    idea = writer.build_script_prompt(WriterInput(idea_block="## Idea: Sunday is dead", angle_block="## Angle: A1",
                                                  persona_block="## Persona: Priya"))
    assert "Idea to develop" in idea and "## Angle: A1" in idea and "## Persona: Priya" in idea


def test_prompt_regenerate_note():
    prompt = writer.build_script_prompt(WriterInput(brief="x", regenerate=True, previous_title="Old"))
    assert 'REGENERATION' in prompt and '"Old"' in prompt


def test_script_schema_is_valid_for_google_genai():
    from google.genai import types

    schema = writer.build_script_schema()
    types.Schema.model_validate(schema)
    assert set(schema["properties"]["hooks"]["required"]) == {"a", "b", "c"}


# ── normalizer ──

def test_normalize_clean_script():
    out = writer.normalize_script(clean_script(), "dubai")
    assert out["hooks"]["a"]["type"] == "question" and out["hooks"]["c"]["type"] == "in_medias_res_ui"
    assert out["word_count"] == 58 and out["tokens_used"] == ["city", "city_venues_scanned"]
    assert out["hashtags"][0] == "dubainightlife" and out["end_card"]["line"] == "Tonight is allowed."


def test_normalize_pads_missing_hooks_like_kashify():
    data = clean_script()
    data["hooks"] = {"a": data["hooks"]["a"]}
    out = writer.normalize_script(data)
    assert out["hooks"]["b"]["say"] == out["hooks"]["a"]["say"] and out["hooks"]["b"]["type"] == "behaviour_enemy"


def test_normalize_accepts_kashify_shaped_answer():
    data = clean_script()
    data.pop("hooks")
    data["hookVariants"] = [{"spokenLine": "One?", "onScreenText": "ONE"}, {"spokenLine": "Two", "onScreenText": "TWO"}]
    data["lines"] = [{"spoken": "Hi.", "visualDirection": "v", "onScreenText": "HI"}]
    out = writer.normalize_script(data)
    assert out["hooks"]["a"]["say"] == "One?" and out["hooks"]["c"]["say"] == "Two" and out["lines"][0]["on_screen"] == "HI"


def test_normalize_computes_runtime_when_missing():
    data = clean_script()
    data.pop("runtime_s")
    assert writer.normalize_script(data)["runtime_s"] == round(58 / 2.6 + 6 * 0.5, 1)


def test_normalize_strips_hash_and_collects_tokens_from_text():
    data = script_with(hashtags=["#tonight", "  "], tokens_used=[])
    out = writer.normalize_script(data)
    assert out["hashtags"] == ["tonight"] and "city_venues_scanned" in out["tokens_used"]


@pytest.mark.parametrize("payload,match", [({}, "Empty"), ({"hooks": {}, "lines": [{"say": "x"}]}, "hook"),
                                           ({"hooks": {"a": {"say": "x"}}, "lines": []}, "No lines")])
def test_normalize_errors(payload, match):
    with pytest.raises(ScriptParseError, match=match):
        writer.normalize_script(payload)


def test_parse_script_response_rejects_prose():
    with pytest.raises(ScriptParseError):
        writer.parse_script_response("I cannot do that")


# ── generate with mocked LLM ──

def test_generate_passes_first_time():
    gemini = FakeGemini(text_responses=[clean_script()])
    result = writer.generate_script(ref_input(), gemini)
    assert result.passed and result.attempts == 1 and result.model == "fake-model" and result.cost_usd > 0


def test_retry_with_feedback_fixes_seeded_download():
    bad = clean_script()
    bad["lines"][4]["say"] = "Download Where's My Vibe and it puts it all on one map."
    gemini = FakeGemini(text_responses=[bad, clean_script()])
    result = writer.generate_script(ref_input(), gemini)
    assert result.passed and result.attempts == 2 and len(result.history) == 2
    assert result.history[0]["wmv"]["violations"][0]["rule"] == "download"
    assert "Fix from the last attempt:" in gemini.prompts[1] and "download" in gemini.prompts[1].split("Fix from the last attempt:")[1]


def test_retry_with_feedback_fixes_typed_329():
    bad = clean_script()
    bad["lines"][1]["say"] = "In 329 venues' Instagram stories. Gone by morning."
    gemini = FakeGemini(text_responses=[bad, clean_script()])
    result = writer.generate_script(ref_input(), gemini)
    assert result.passed and '"329"' in gemini.prompts[1]


def test_gives_up_after_two_retries_and_flags():
    bad = clean_script()
    bad["lines"][0]["say"] = "Exhibit A."
    gemini = FakeGemini(text_responses=[bad, bad, bad])
    result = writer.generate_script(ref_input(), gemini)
    assert not result.passed and result.attempts == 1 + config.WMV_GUARDRAIL_RETRIES == 3
    assert result.report["wmv"]["violations"][0]["rule"] == "exhibit"


def test_parse_failure_retries_with_json_note():
    gemini = FakeGemini(text_responses=["garbage", clean_script()])
    result = writer.generate_script(WriterInput(brief="b"), gemini)
    assert result.passed and "RETRY: previous output was invalid JSON" in gemini.prompts[1]


def test_two_parse_failures_raise():
    with pytest.raises(ScriptParseError):
        writer.generate_script(WriterInput(brief="b"), FakeGemini(text_responses=["x", "y"]))


def test_copying_the_source_is_flagged_by_similarity():
    copied = clean_script()
    copied["lines"][2]["say"] = ("The other shapes sit in the back of the cupboard waiting for a dinner party "
                                 "that never happens.")
    result = writer.generate_script(ref_input(), FakeGemini(text_responses=[copied, clean_script()]))
    assert result.history[0]["similarity"]["passed"] is False and result.passed


# ── inputs from the graph + the job ──

def _blueprinted_ref(db) -> int:
    ref_id = store.upsert_ref(db, "https://www.instagram.com/reel/ABC/", "instagram", creator="pastaqueen",
                              meta={"shortcode": "ABC", "caption": "pasta"})
    structure = db.upsert_node("structure", "Guess and reveal (ref 1)")
    store.update_ref(db, ref_id, status="blueprinted", blueprint=blueprint_dict(),
                     meta={"structure_node_id": structure, "creator_name": "Pasta Queen"})
    return ref_id


def test_build_input_from_ref(cdb):
    ref_id = _blueprinted_ref(cdb)
    inp, links = writer.build_input(cdb, {"ref_id": ref_id, "city": "bangalore"})
    assert inp.blueprint and inp.source_username == "pastaqueen" and inp.city == "bangalore" and links["structure"]


def test_build_input_from_idea_with_angle_and_persona(cdb):
    idea = cdb.upsert_node("idea", "Sunday is not dead", body="Pitch here", meta={"hooks": ["Dead? Look again."]})
    angle = cdb.upsert_node("angle", "A1 They sell tickets", body="Category angle")
    persona = cdb.upsert_node("persona", "Analysis Paralysis Priya", body="Can't pick")
    inp, links = writer.build_input(cdb, {"idea_id": idea, "angle_id": angle, "persona_id": persona, "city": "paris"})
    assert "Pitch here" in inp.idea_block and "Dead? Look again." in inp.idea_block
    assert "A1 They sell tickets" in inp.angle_block and "Priya" in inp.persona_block and inp.city == "dubai"
    assert links["idea"] == idea


@pytest.mark.parametrize("payload", [{}, {"brief": "   "}, {"idea_id": 999}])
def test_build_input_errors(cdb, payload):
    with pytest.raises(ValueError):
        writer.build_input(cdb, payload)


def test_build_input_ref_without_blueprint(cdb):
    ref_id = store.upsert_ref(cdb, "https://www.instagram.com/reel/NOPE/", "instagram")
    with pytest.raises(ValueError, match="no blueprint"):
        writer.build_input(cdb, {"ref_id": ref_id})


def test_run_script_job_from_ref_stores_version_report_and_graph(cdb):
    ref_id = _blueprinted_ref(cdb)
    angle = cdb.upsert_node("angle", "A2 Built for your taste")
    style_node = cdb.upsert_node("style", "Vox · evidence desk", meta={"id": "voxA"})
    result = writer.run_script_job(cdb, {"ref_id": ref_id, "angle_id": angle, "city": "dubai"},
                                   gemini=FakeGemini(text_responses=[clean_script()]))
    script = store.get_script(cdb, result["script_id"])
    assert script["status"] == "in_review" and script["style_id"] == "voxA" and script["origin"] == "reference"
    assert script["guardrail_report"]["passed"] and len(script["draft"]["scene_plan"]) == 6
    node = result["node_id"]
    edges = {(r["dst"], r["type"]) for r in cdb.conn.execute("SELECT dst, type FROM edges WHERE src=?", (node,))}
    structure = store.get_ref(cdb, ref_id)["meta"]["structure_node_id"]
    assert {(structure, "derived_from"), (angle, "exemplifies"), (style_node, "rendered_in")} <= edges


def test_run_script_job_appends_versions(cdb):
    gemini = FakeGemini(text_responses=[clean_script(), clean_script()])
    first = writer.run_script_job(cdb, {"brief": "group chat"}, gemini=gemini)
    second = writer.run_script_job(cdb, {"brief": "group chat", "script_id": first["script_id"], "regenerate": True,
                                         "previous_title": "x"}, gemini=gemini)
    assert second["version"] == 2 and len(store.get_script(cdb, first["script_id"])["versions"]) == 2
    assert json.loads(json.dumps(store.list_scripts(cdb)))[0]["conceptTitle"] == "The plans you never see"


def test_normalize_repairs_missing_end_card():
    from reels_kg.wmv import brand
    from reels_kg.wmv.writer import normalize_script

    raw = {"hooks": {"a": {"say": "Q?"}}, "lines": [{"say": "One."}, {"say": "Your Friday happens."}]}
    out = normalize_script(raw)
    assert out["lines"][-1]["say"] == f"Your Friday happens. {brand.END_CARD_LINE}"
    assert out["end_card"] == {"payoff": "Your Friday happens.", "line": brand.END_CARD_LINE, "url": brand.SITE}


def test_script_prompt_includes_the_reel_playbook_for_a_brief():
    prompt = writer.build_script_prompt(writer.WriterInput(brief="going out on a Tuesday"))
    assert "## Script craft (from WMV's reel playbook)" in prompt


def test_script_prompt_playbook_sits_before_the_hard_rules():
    prompt = writer.build_script_prompt(writer.WriterInput(brief="going out on a Tuesday"))
    assert prompt.index("## Script craft") < prompt.index("## Hard rules")


def test_script_playbook_leaks_no_banned_words_or_source_codes():
    text = writer.SCRIPT_PLAYBOOK.lower()
    assert "exhibit" not in text and "shortcode" not in text and not re.search(r"\bD[A-Za-z0-9_-]{10}\b", writer.SCRIPT_PLAYBOOK)
