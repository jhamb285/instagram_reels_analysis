"""Parsers against the REAL WMV markdown/JSON files (skipped when the sources are absent)."""
from __future__ import annotations

import json

from reels_kg.wmv.ingest_md import (
    V2_DIR, PillarResolver, concept_for_vo_key, framework_resolver, parse_angles, parse_concepts,
    parse_emotions, parse_founder_episodes, parse_framework, parse_hook_bank_v2, parse_motion_scripts,
    parse_personas, parse_picks, parse_rejects, parse_styles, parse_tone_refs, parse_vo_scripts,
    pretty_title, vo_key_for_concept,
)
from reels_kg.wmv.ingest_md import V1_FRAMEWORK


def _framework(read_source):
    return parse_framework(read_source(V1_FRAMEWORK), "test")


def _glob_text(sources, pattern):
    return next((sources.marketing_root / V2_DIR).glob(pattern)).read_text()


def test_framework_has_22_pillars(read_source):
    res = _framework(read_source)
    assert res.count("pillar") == 22


def test_framework_pillar_numbers_are_1_to_22(read_source):
    res = _framework(read_source)
    assert sorted(n.meta["number"] for n in res.nodes if n.type == "pillar") == list(range(1, 23))


def test_framework_has_50_hook_bank_entries(read_source):
    res = _framework(read_source)
    assert sum(1 for n in res.nodes if n.type == "hook" and n.meta.get("bank") == "v1-50") == 50


def test_framework_hooks_link_to_pillars(read_source):
    res = _framework(read_source)
    assert sum(1 for e in res.edges if e.type == "exemplifies") >= 50


def test_framework_emits_trigger_and_resolution_emotions(read_source):
    res = _framework(read_source)
    evidence = {e.evidence for e in res.edges if e.type == "evokes_emotion"}
    assert evidence == {"trigger", "resolution"}


def test_framework_anti_personas_cover_gallery(read_source):
    res = _framework(read_source)
    assert len({n.title for n in res.nodes if n.type == "persona"}) >= 23


def test_resolver_maps_short_tags_to_pillars(read_source):
    resolver = framework_resolver(_framework(read_source))
    assert resolver.resolve("Zeigarnik") == "The Zeigarnik Effect (Incomplete Loops)"
    assert resolver.resolve("Aspirational ID") == "Aspirational Identity"
    assert resolver.resolve("FOMO") == "FOMO (Fear of Missing Out)"


def test_resolver_returns_none_for_unknown_label():
    assert PillarResolver([(1, "FOMO (Fear of Missing Out)")]).resolve("Convenience") is None


def test_resolver_scan_needs_two_mentions():
    resolver = PillarResolver([(1, "FOMO (Fear of Missing Out)")])
    assert resolver.scan("fomo once") == {}
    assert resolver.scan("FOMO and more FOMO") == {"FOMO (Fear of Missing Out)": 2}


def test_pretty_title_keeps_acronyms():
    assert pretty_title("FOMO (Fear of Missing Out)") == "FOMO (Fear of Missing Out)"
    assert pretty_title("LOSS AVERSION") == "Loss Aversion"


def test_angles_parse_twelve(read_source):
    res = parse_angles(read_source("strategy/MASTER_ANGLES.md"), "t", framework_resolver(_framework(read_source)))
    assert res.count("angle") == 12


def test_angles_codes_a1_to_a12(read_source):
    res = parse_angles(read_source("strategy/MASTER_ANGLES.md"), "t", framework_resolver(_framework(read_source)))
    assert {n.meta["code"] for n in res.nodes if n.type == "angle"} == {f"A{i}" for i in range(1, 13)}


def test_kill_table_items_are_flagged_killed(read_source):
    res = parse_angles(read_source("strategy/MASTER_ANGLES.md"), "t", framework_resolver(_framework(read_source)))
    killed = [n for n in res.nodes if n.status == "killed"]
    assert len(killed) >= 10 and all(n.meta.get("kill_list") for n in killed)


def test_kill_table_names_replacement_angle(read_source):
    res = parse_angles(read_source("strategy/MASTER_ANGLES.md"), "t", framework_resolver(_framework(read_source)))
    killers = {e.src.meta[1] for e in res.edges if e.type == "kills"}
    assert {"A8", "A11"} <= killers


def test_angles_emit_two_enemy_faces(read_source):
    res = parse_angles(read_source("strategy/MASTER_ANGLES.md"), "t", framework_resolver(_framework(read_source)))
    assert {n.title for n in res.nodes if n.type == "enemy"} == {"Pay-to-play discovery", "Loneliness"}


def test_personas_v2_library_has_14_active(sources, read_source):
    res = parse_personas(_glob_text(sources, "REF_01*.md"), "t", framework_resolver(_framework(read_source)))
    active = {n.title for n in res.nodes if n.type == "persona" and n.status == "active"}
    assert len(active) == 14


def test_personas_archived_are_killed(sources, read_source):
    res = parse_personas(_glob_text(sources, "REF_01*.md"), "t", framework_resolver(_framework(read_source)))
    assert any(n.title == "Generic Geeta" and n.status == "killed" for n in res.nodes)


def test_emotions_seven_options(sources):
    res = parse_emotions(_glob_text(sources, "REF_03*.md"), "t")
    assert {n.title for n in res.nodes} >= {"Relief", "Belonging", "Permission"} and res.count("emotion") == 7


def test_tone_refs_become_creator_refs(sources):
    res = parse_tone_refs(_glob_text(sources, "REF_02*.md"), "t")
    assert res.count("creator_ref") >= 15
    assert any(n.title == "Duolingo" and n.meta.get("locked") for n in res.nodes)
    assert any(n.title == "MSCHF" and n.status == "killed" for n in res.nodes)


def test_v2_hook_bank_has_35(sources):
    res = parse_hook_bank_v2(_glob_text(sources, "V2_3DAILY_AUTOMATION_TEMPLATE*.md"), "t")
    assert res.count("hook") == 35 and not res.warnings


def test_motion_series_map_has_11_scripts(read_source):
    res = parse_motion_scripts(read_source("content/motion-graphics/MOTION_SCRIPTS_V2.md"), "t")
    assert res.count("script") == 11


def test_founder_episodes_parse_both_tracks(read_source):
    res = parse_founder_episodes(read_source("content/founder-episodes/README.md"), "t")
    tracks = {n.meta["track"] for n in res.nodes}
    assert tracks == {"founder", "x-explainer"} and res.count("story_thread") >= 14


def _vo_inputs(sources):
    hf = sources.hyperframes_root
    data = json.loads((hf / "videos/_series/vo-scripts.json").read_text())
    concepts = parse_concepts((hf / "videos/renders/vox2/web/index.html").read_text())
    skill = (sources.skills_root / "wmv-hooks/SKILL.md").read_text()
    memory = sources.memory_file.read_text() if sources.memory_file.exists() else ""
    return data, concepts, parse_picks(skill, memory), parse_rejects(skill)


def test_vo_scripts_have_at_least_13_scripts(sources):
    data, concepts, picks, rejects = _vo_inputs(sources)
    res = parse_vo_scripts(data, "t", concepts, picks, rejects, "skill")
    assert res.count("script") >= 13


def test_picks_include_client_keepers(sources):
    _, _, picks, _ = _vo_inputs(sources)
    assert {"02A", "02B", "05A", "10A", "10B", "03A", "03B", "explainerA"} <= picks


def test_vo_scripts_record_picked_and_rejected_feedback(sources):
    data, concepts, picks, rejects = _vo_inputs(sources)
    res = parse_vo_scripts(data, "t", concepts, picks, rejects, "skill")
    actions = {f.action for f in res.feedback}
    assert actions == {"picked", "rejected"}


def test_rejected_hook_matches_existing_line(sources):
    data, concepts, picks, rejects = _vo_inputs(sources)
    res = parse_vo_scripts(data, "t", concepts, picks, rejects, "skill")
    assert any(n.title.startswith("Seen by six") and n.status == "rejected" for n in res.nodes)


def test_styles_yaml_has_17(sources):
    res = parse_styles(sources.styles_yaml.read_text(), "t")
    assert res.count("style") == 17


def test_concept_key_round_trip():
    for key in ("10", "01", "explainer", "showreel", "vox-myth-monday", "vox2-guess"):
        assert vo_key_for_concept(concept_for_vo_key(key)) == key
