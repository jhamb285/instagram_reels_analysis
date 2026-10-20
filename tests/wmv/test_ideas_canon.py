"""Emotion canonicalisation: the noisy emotion labels fold into ~14 canonical emotions with priors."""
from __future__ import annotations

from reels_kg.wmv.ingest_md import (
    CANONICAL_EMOTIONS, EMOTION_PRIORS, EdgeRec, Loader, NodeRec, ParseResult, Ref, canonical_emotion,
    canonicalize_emotions,
)


def test_canonical_emotion_folds_split_anxiety_dread():
    assert canonical_emotion("Dread") == "Anxiety"


def test_canonical_emotion_is_case_insensitive():
    assert canonical_emotion("warm memory") == "Nostalgia"


def test_canonical_emotion_maps_fomo_long_form():
    assert canonical_emotion("Fear of missing out") == "FOMO"


def test_canonical_emotion_keeps_canonical_names():
    assert canonical_emotion("Relief") == "Relief"


def test_canonical_emotion_passes_unknown_through():
    assert canonical_emotion("Schadenfreude") == "Schadenfreude"


def test_canonical_set_has_12_to_15_emotions():
    assert 12 <= len(CANONICAL_EMOTIONS) <= 15


def test_priors_are_the_five_master_angles_weights():
    assert EMOTION_PRIORS == {"Relief": 0.30, "Belonging": 0.25, "Curiosity": 0.20, "FOMO": 0.15, "Identity": 0.10}


def test_priors_are_canonical():
    assert set(EMOTION_PRIORS) <= set(CANONICAL_EMOTIONS)


def test_aliases_are_unique_across_canonicals():
    aliases = [a for values in CANONICAL_EMOTIONS.values() for a in values]
    assert len(aliases) == len(set(aliases))


def _legacy(db):
    pillar = db.upsert_node("pillar", "Loss Aversion")
    dread = db.upsert_node("emotion", "Dread")
    anxiety = db.upsert_node("emotion", "Anxiety")
    db.upsert_edge(pillar, dread, "evokes_emotion", weight=1.0, evidence="trigger")
    db.upsert_edge(pillar, anxiety, "evokes_emotion", weight=0.8, evidence="trigger")
    db.add_feedback(dread, "picked", "x", source="s")
    return pillar, dread


def test_canonicalize_merges_legacy_nodes(db):
    _legacy(db)
    canonicalize_emotions(db)
    titles = [r["title"] for r in db.conn.execute("SELECT title FROM nodes WHERE type='emotion'")]
    assert titles == ["Anxiety"]


def test_canonicalize_rewires_edges_keeping_max_weight(db):
    pillar, _ = _legacy(db)
    canonicalize_emotions(db)
    anxiety = db.find_node("emotion", "Anxiety")["id"]
    row = db.conn.execute("SELECT weight FROM edges WHERE src=? AND dst=?", (pillar, anxiety)).fetchone()
    assert row["weight"] == 1.0


def test_canonicalize_moves_feedback(db):
    _legacy(db)
    canonicalize_emotions(db)
    anxiety = db.find_node("emotion", "Anxiety")["id"]
    assert db.conn.execute("SELECT target FROM feedback").fetchone()["target"] == anxiety


def test_canonicalize_sets_prior_and_canonical_meta(db):
    db.upsert_node("emotion", "Ease")
    canonicalize_emotions(db)
    relief = db.find_node("emotion", "Relief")
    assert '"weight": 0.3' in relief["meta_json"] and '"canonical": true' in relief["meta_json"]


def test_canonicalize_is_idempotent(db):
    _legacy(db)
    first = canonicalize_emotions(db)
    second = canonicalize_emotions(db)
    assert (first["merged"], second["merged"], second["emotions"]) == (1, 0, 1)


def test_loader_folds_emotion_records_and_refs(db):
    res = ParseResult("t", nodes=[NodeRec("pillar", "P"), NodeRec("emotion", "Excitement")],
                      edges=[EdgeRec(Ref("pillar", "P"), Ref("emotion", "Momentum", autocreate=True), "evokes_emotion")])
    Loader(db).load([res])
    assert [r["title"] for r in db.conn.execute("SELECT title FROM nodes WHERE type='emotion'")] == ["Anticipation"]


def test_real_ingest_has_only_canonical_emotions(ingested):
    db, _ = ingested
    titles = {r["title"] for r in db.conn.execute("SELECT title FROM nodes WHERE type='emotion'")}
    assert titles <= set(CANONICAL_EMOTIONS) and 12 <= len(titles) <= 15


def test_real_ingest_keeps_priors(ingested):
    db, _ = ingested
    assert db.find_node("emotion", "Relief")["meta_json"].count('"weight": 0.3') == 1


def test_real_ingest_reports_emotion_merge(ingested):
    _, report = ingested
    assert report["emotions"]["emotions"] == report["stats"]["nodes_by_type"]["emotion"]
