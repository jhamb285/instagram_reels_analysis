"""End-to-end ingest on the real files + DB idempotency/upsert behaviour."""
from __future__ import annotations

import sqlite3

import pytest

from reels_kg.wmv.db import SCHEMA_VERSION, WMVDB, normalize_title
from reels_kg.wmv.ingest_md import Sources, ingest_all
from reels_kg.wmv.ingest_reels import import_reels


def test_counts_match_plan(ingested):
    by_type = ingested[0].stats()["nodes_by_type"]
    assert by_type["pillar"] == 22
    assert by_type["angle"] == 12
    assert by_type["persona"] >= 10
    assert by_type["hook"] >= 80
    assert by_type["script"] >= 13
    assert by_type["style"] == 17


def test_every_node_has_provenance(ingested):
    db, _ = ingested
    missing = db.conn.execute("SELECT COUNT(*) FROM nodes WHERE source_file IS NULL OR source_file=''").fetchone()[0]
    assert missing == 0


def test_kill_gating_hides_killed_from_graph(ingested):
    db, _ = ingested
    visible = {n["status"] for n in db.graph()["nodes"]}
    assert "killed" not in visible and "rejected" not in visible


def test_graveyard_includes_killed(ingested):
    db, _ = ingested
    assert any(n["status"] == "killed" for n in db.graph(include_killed=True)["nodes"])


def test_hooks_breaking_kill_rules_are_killed(ingested):
    db, report = ingested
    row = db.find_node("hook", "Our AI is smart. Not always correct. But very smart.")
    assert row["status"] == "killed" and report["kill_gated_hooks"] >= 1


def test_ingest_twice_gives_same_counts(ingested, sources):
    db, report = ingested
    second = ingest_all(db, sources)
    assert second["stats"] == report["stats"]


def test_styles_linked_to_scripts(ingested):
    assert ingested[0].stats()["edges_by_type"]["rendered_in"] >= 13


def test_picked_edges_exist(ingested):
    assert ingested[0].stats()["edges_by_type"]["picked"] >= 8


def test_neighbourhood_returns_two_hops(ingested):
    db, _ = ingested
    pillar = db.find_node("pillar", "FOMO (Fear of Missing Out)")
    hood = db.neighbourhood(pillar["id"])
    assert {n["hop"] for n in hood["neighbours"]} == {1, 2}


def test_neighbourhood_missing_node_is_none(db):
    assert db.neighbourhood(999999) is None


def test_ingest_with_missing_roots_warns(db, tmp_path):
    report = ingest_all(db, Sources(marketing_root=tmp_path / "nope", hyperframes_root=tmp_path / "nope",
                                    skills_root=tmp_path / "nope", memory_file=tmp_path / "nope.md"))
    assert any("missing source" in w for w in report["warnings"])


def test_normalize_title_folds_case_quotes_and_articles():
    assert normalize_title("The “FOMO”!") == normalize_title('fomo')


def test_upsert_node_dedups_on_normalized_title(db):
    first = db.upsert_node("hook", "Stop scrolling.")
    assert db.upsert_node("hook", "  stop SCROLLING ") == first


def test_upsert_keeps_status_when_none(db):
    node = db.upsert_node("persona", "Lonely Lina", status="killed")
    db.upsert_node("persona", "Lonely Lina")
    assert db.get_node(node)["status"] == "killed"


def test_upsert_merges_meta(db):
    node = db.upsert_node("idea", "x idea", meta={"a": 1})
    db.upsert_node("idea", "x idea", meta={"b": 2})
    assert db.get_node(node)["meta_json"] == '{"a": 1, "b": 2}'


def test_upsert_rejects_unknown_type(db):
    with pytest.raises(ValueError, match="Unknown node type"):
        db.upsert_node("banana", "x")


def test_upsert_rejects_empty_title(db):
    with pytest.raises(ValueError, match="empty"):
        db.upsert_node("idea", "  ")


def test_upsert_edge_is_idempotent(db):
    a, b = db.upsert_node("idea", "a"), db.upsert_node("idea", "b")
    assert db.upsert_edge(a, b, "similar_to") == db.upsert_edge(a, b, "similar_to", weight=0.5)
    assert db.stats()["edges"] == 1


def test_upsert_edge_ignores_self_loop(db):
    a = db.upsert_node("idea", "a")
    assert db.upsert_edge(a, a, "similar_to") is None


def test_upsert_edge_rejects_unknown_type(db):
    a, b = db.upsert_node("idea", "a"), db.upsert_node("idea", "b")
    with pytest.raises(ValueError):
        db.upsert_edge(a, b, "likes")


def test_migrate_is_idempotent(db):
    db.migrate()
    assert db.schema_version() == SCHEMA_VERSION


def test_graph_filters_types(db):
    db.upsert_node("idea", "a")
    db.upsert_node("hook", "b")
    assert {n["type"] for n in db.graph(types=["hook"])["nodes"]} == {"hook"}


def test_feedback_upsert_is_idempotent(db):
    node = db.upsert_node("hook", "h")
    db.add_feedback(node, "picked", "client_pick", source="s")
    db.add_feedback(node, "picked", "client_pick", source="s")
    assert db.stats()["feedback"] == 1


def _fake_brain(path):
    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE reels (id INTEGER PRIMARY KEY, url TEXT, shortcode TEXT, display_name TEXT, categorization TEXT,
      status TEXT, hook_text TEXT, post_type TEXT, duration_seconds REAL);
    CREATE TABLE reel_entities (id INTEGER PRIMARY KEY, name TEXT, entity_type TEXT, mention_count INTEGER);
    CREATE TABLE reel_edges (id INTEGER PRIMARY KEY, source_type TEXT, source_id INTEGER, target_type TEXT,
      target_id INTEGER, edge_type TEXT, weight REAL);
    INSERT INTO reels VALUES (1,'u','abc','Reel One','{}','extracted','hook','reel',12.0);
    INSERT INTO reels VALUES (2,'u2','def',NULL,'{}','pending',NULL,'reel',0);
    INSERT INTO reel_entities VALUES (1,'question hook','hook_type',3),(2,'dubai','location',9);
    INSERT INTO reel_edges VALUES (1,'reel',1,'entity',1,'features',0.9),(2,'reel',1,'entity',2,'features',1);
    """)
    conn.commit()
    conn.close()


def test_import_reels_reads_readonly_and_maps_entities(db, tmp_path):
    _fake_brain(tmp_path / "brain.sqlite")
    result = import_reels(db, tmp_path / "brain.sqlite")
    assert result == {"reels": 1, "entities": 1, "edges": 1, "pending": 1}


def test_import_reels_is_idempotent(db, tmp_path):
    _fake_brain(tmp_path / "brain.sqlite")
    import_reels(db, tmp_path / "brain.sqlite")
    import_reels(db, tmp_path / "brain.sqlite")
    assert db.stats()["nodes_by_type"] == {"reel": 1, "structure": 1}


def test_import_reels_skips_missing_db(db, tmp_path):
    assert "skipped" in import_reels(db, tmp_path / "missing.sqlite")


def test_import_reels_skips_db_without_tables(db, tmp_path):
    sqlite3.connect(tmp_path / "empty.sqlite").close()
    assert import_reels(db, tmp_path / "empty.sqlite")["skipped"] == "source DB has no reels tables"
