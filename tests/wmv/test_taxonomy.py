"""Taxonomy groups: placing reels-kg entities, importing into groups, and the one-off regroup."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from reels_kg.wmv import taxonomy
from reels_kg.wmv.ideas import Snapshot, slot_pools
from reels_kg.wmv.ingest_md import ParseResult, _parse_keep_kill
from reels_kg.wmv.ingest_reels import import_reels
from reels_kg.wmv.regroup import regroup, upsert_group


def _group_title(name: str, entity_type: str, node_type: str = "structure") -> str | None:
    spot = taxonomy.place(node_type, name, entity_type)
    return spot.group.title if spot.group else None


# Real reels-kg names (from the 2026-10-22 server DB) and where they belong.
@pytest.mark.parametrize("name, entity_type, group", [
    ("problem-solution", "narrative_arc", "Problem → solution"),
    ("problem agitation solution cta", "narrative_arc", "Problem → solution"),
    ("structured step-by-step workflow", "content_formula", "Step-by-step tutorial"),
    ("hook slide + multiple 'pro tips' slides + cta slide", "content_formula", "Numbered list or ranking"),
    ("problem statement + current misconception + underlying truth + actionable shift", "content_formula",
     "Explainer or framework"),
    ("premise setup + varied payoffs + time-of-day progression", "content_formula", "Story, skit or montage"),
    ("introduction + credibility + 4 key trends (with examples) + overarching trend + cta", "content_formula",
     "News or trend roundup"),
    ("bold claim + tool demo (screen recording with narration) + benefit", "content_formula", "Bold claim → proof"),
    ("bold_claim", "hook_type", "Bold or contrarian claim"),
    ("statistic", "hook_type", "Number or stat"),
    ("starter pack meme format", "hook_pattern", "Visual pattern interrupt"),
    ("open loop via zero budget claim", "retention_mechanic", "Curiosity gap or open loop"),
    ("question", "retention_mechanic", "Question or direct address"),
    ("new info", "retention_mechanic", "Keeps them watching"),
    ("emotional shift", "retention_mechanic", "Keeps them watching"),
    ("utility swipe file", "virality_trigger", "Share trigger"),
    ("comment keyword cta", "cta_type", "Call to action"),
])
def test_should_place_real_structure_names_in_their_group(name, entity_type, group):
    assert _group_title(name, entity_type) == group


@pytest.mark.parametrize("name, group", [
    ("direct-to-camera selfie talking head", "Talking head"),
    ("talking head with composite background", "Green screen"),
    ("text-heavy carousel", "Carousel"),
    ("split-screen creator over tier list", "Split screen"),
    ("raw b-roll montage", "B-roll montage"),
])
def test_should_place_real_format_names_in_their_group(name, group):
    assert _group_title(name, "content_format", "format") == group


def test_should_turn_pacing_into_a_reel_tag():
    assert taxonomy.place("structure", "fast pacing", "pacing_style").tag == ("pacing_tags", "fast pacing")


def test_should_turn_duration_formats_into_a_reel_tag():
    assert taxonomy.place("format", "long (60s+)", "content_format").tag == ("duration_tags", "long (60s+)")


@pytest.mark.parametrize("node_type, name, entity_type", [
    ("structure", "no cta", "cta_type"), ("format", "mp4 video", "content_format"),
])
def test_should_drop_names_that_say_nothing(node_type, name, entity_type):
    assert taxonomy.place(node_type, name, entity_type).drop


def test_should_leave_unmatched_story_shape_unsorted():
    assert taxonomy.place("structure", "zzz", "content_formula").unsorted


def test_should_give_every_attention_beat_a_group():
    assert _group_title("anything at all", "virality_trigger") == "Share trigger"


# ── Import ──

def _brain(path: Path, entities: list[tuple[int, str, str]], features: list[tuple[int, float]]) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE reels (id INTEGER PRIMARY KEY, url TEXT, shortcode TEXT, display_name TEXT, categorization TEXT,
      status TEXT, hook_text TEXT, post_type TEXT, duration_seconds REAL);
    CREATE TABLE reel_entities (id INTEGER PRIMARY KEY, name TEXT, entity_type TEXT, mention_count INTEGER);
    CREATE TABLE reel_edges (id INTEGER PRIMARY KEY, source_type TEXT, source_id INTEGER, target_type TEXT,
      target_id INTEGER, edge_type TEXT, weight REAL);
    INSERT INTO reels VALUES (1,'u','abc','Reel One','{}','extracted','hook','reel',12.0);
    """)
    conn.executemany("INSERT INTO reel_entities VALUES (?,?,?,1)", entities)
    conn.executemany("INSERT INTO reel_edges(source_type, source_id, target_type, target_id, edge_type, weight) "
                     "VALUES ('reel',1,'entity',?,'features',?)", features)
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def brain(tmp_path):
    return _brain(tmp_path / "brain.sqlite",
                  [(1, "open loop", "retention_mechanic"), (2, "curiosity_gap", "hook_type"),
                   (3, "fast pacing", "pacing_style"), (4, "no cta", "cta_type")],
                  [(1, 0.4), (2, 0.9), (3, 1.0), (4, 1.0)])


def _structures(db) -> list[str]:
    return [r["title"] for r in db.conn.execute("SELECT title FROM nodes WHERE type='structure' ORDER BY title")]


def test_should_import_two_names_of_one_group_as_one_node(db, brain):
    import_reels(db, brain)

    assert _structures(db) == ["Curiosity gap or open loop"]


def test_should_link_reel_to_group_with_strongest_weight(db, brain):
    import_reels(db, brain)

    weight = db.conn.execute("SELECT weight FROM edges WHERE type='exemplifies'").fetchone()["weight"]

    assert weight == 0.9


def test_should_record_merged_names_as_group_aliases(db, brain):
    import_reels(db, brain)

    meta = json.loads(db.find_node("structure", "Curiosity gap or open loop")["meta_json"])

    assert meta["aliases"] == ["curiosity_gap", "open loop"]


def test_should_store_pacing_on_the_reel(db, brain):
    import_reels(db, brain)

    reel = db.conn.execute("SELECT meta_json FROM nodes WHERE type='reel'").fetchone()

    assert json.loads(reel["meta_json"])["pacing_tags"] == ["fast pacing"]


def test_should_not_duplicate_groups_on_reimport(db, brain):
    import_reels(db, brain)
    import_reels(db, brain)

    assert db.stats()["nodes_by_type"] == {"reel": 1, "structure": 1}


# ── Regroup of nodes imported before the groups ──

@pytest.fixture
def legacy(db):
    reel = db.upsert_node("reel", "Reel One (abc)")
    old = {name: db.upsert_node("structure", name, meta={"entity_type": et, "from_reels": True})
           for name, et in (("open loop", "retention_mechanic"), ("open_loop", "retention_mechanic"),
                            ("fast", "pacing_style"), ("none", "cta_type"))}
    for node in old.values():
        db.upsert_edge(reel, node, "exemplifies", weight=0.5)
    keep = db.upsert_node("idea", "Homepage animation spec", meta={"keep_list": True})
    return {"reel": reel, "keep": keep, **old}


def test_should_move_reel_links_onto_the_group(db, legacy):
    regroup(db)

    group = db.find_node("structure", "Curiosity gap or open loop")["id"]

    assert db.conn.execute("SELECT COUNT(*) FROM edges WHERE src=? AND dst=?", (legacy["reel"], group)).fetchone()[0] == 1


def test_should_hide_merged_originals(db, legacy):
    regroup(db)

    assert db.get_node(legacy["open loop"])["status"] == "rejected"


def test_should_hide_doc_work_items(db, legacy):
    regroup(db)

    assert db.get_node(legacy["keep"])["status"] == "rejected"


def test_should_tag_reel_with_pacing_from_legacy_node(db, legacy):
    regroup(db)

    assert json.loads(db.get_node(legacy["reel"])["meta_json"])["pacing_tags"] == ["fast"]


def test_should_find_nothing_left_on_second_regroup(db, legacy):
    regroup(db)

    assert regroup(db).get("hidden", 0) == 0


def test_should_give_group_the_proper_title_when_old_node_had_its_name(db):
    db.upsert_node("structure", "problem solution", meta={"entity_type": "narrative_arc", "from_reels": True})

    regroup(db)

    assert _structures(db) == ["Problem → solution"]


# ── Consumers ──

def test_should_offer_only_story_shapes_as_idea_structures(db):
    shape = upsert_group(db, "structure", taxonomy.STRUCTURE_GROUPS[0])
    upsert_group(db, "structure", next(g for g in taxonomy.STRUCTURE_GROUPS if g.kind == taxonomy.HOOK))
    db.conn.commit()

    assert slot_pools(Snapshot.load(db))["structure"] == [shape]


def test_should_skip_formats_wmv_does_not_make_in_ideas(db):
    talking = next(g for g in taxonomy.FORMAT_GROUPS if g.title == "Talking head")
    carousel = next(g for g in taxonomy.FORMAT_GROUPS if g.title == "Carousel")
    upsert_group(db, "format", talking)
    keep = upsert_group(db, "format", carousel)
    db.conn.commit()

    assert slot_pools(Snapshot.load(db))["format"] == [keep]


def test_should_not_create_nodes_for_keep_rows():
    text = ("## KEEP (survives, slots into an angle above)\n\n| Item | Slots into |\n|---|---|\n"
            "| Homepage chaos→order animation spec | A2 |\n")
    res = ParseResult(source="strategy/MASTER_ANGLES.md")

    _parse_keep_kill(text, res, {})

    assert res.nodes == []
