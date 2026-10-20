"""Gemini prose extraction with a mocked client (no network)."""
from __future__ import annotations

import json

import pytest

from reels_kg.wmv import config
from reels_kg.wmv.extract import (
    ExtractionError, build_prompt, chunk_text, default_prose_sources, extract_document, parse_extraction,
    store_extraction,
)


class FakeClient:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.prompts = []

    def analyze_text(self, prompt, system=None, max_tokens=2048, disable_thinking=False):
        self.prompts.append(prompt)
        return self.payloads.pop(0)


PAYLOAD = {
    "nodes": [
        {"type": "story_thread", "title": "The 4-city Friday", "body": "Same problem in four cities."},
        {"type": "persona", "title": "lonely lina", "body": "dup of existing"},
        {"type": "banana", "title": "nope"},
    ],
    "edges": [
        {"src": "The 4-city Friday", "dst": "Lonely Lina", "type": "targets_persona", "evidence": "alone", "confidence": 0.9},
        {"src": "The 4-city Friday", "dst": "Loneliness", "type": "fights_enemy", "evidence": "maybe", "confidence": 0.4},
        {"src": "The 4-city Friday", "dst": "Lonely Lina", "type": "loves", "confidence": 0.9},
    ],
}


@pytest.fixture
def seeded(db):
    db.upsert_node("persona", "Lonely Lina")
    db.upsert_node("enemy", "Loneliness")
    return db


def test_parse_extraction_accepts_fenced_json():
    assert parse_extraction("```json\n{\"nodes\": [], \"edges\": []}\n```") == {"nodes": [], "edges": []}


def test_parse_extraction_rejects_prose():
    with pytest.raises(ExtractionError):
        parse_extraction("Sure! Here are the nodes: ...")


def test_parse_extraction_rejects_wrong_shape():
    with pytest.raises(ExtractionError):
        parse_extraction('{"nodes": "x"}')


def test_store_creates_new_nodes_with_status_new(seeded):
    store_extraction(seeded, PAYLOAD, "f.md")
    assert seeded.find_node("story_thread", "The 4-city Friday")["status"] == "new"


def test_store_dedups_by_normalized_title(seeded):
    stats = store_extraction(seeded, PAYLOAD, "f.md")
    assert stats.nodes_merged == 1 and seeded.stats()["nodes_by_type"]["persona"] == 1


def test_store_drops_unknown_types(seeded):
    stats = store_extraction(seeded, PAYLOAD, "f.md")
    assert len(stats.dropped) == 2


def test_low_confidence_edge_goes_to_review_queue(seeded):
    stats = store_extraction(seeded, PAYLOAD, "f.md")
    queue = seeded.review_queue()
    assert stats.edges_queued == 1 and queue[0]["edge_type"] == "fights_enemy" and queue[0]["confidence"] == 0.4


def test_high_confidence_edge_added_with_evidence(seeded):
    store_extraction(seeded, PAYLOAD, "f.md")
    row = seeded.conn.execute("SELECT * FROM edges WHERE type='targets_persona'").fetchone()
    assert row["evidence"] == "alone" and row["weight"] == 0.9


def test_unresolvable_edge_endpoint_is_queued(seeded):
    stats = store_extraction(seeded, {"nodes": [], "edges": [
        {"src": "Ghost", "dst": "Lonely Lina", "type": "references", "evidence": "e", "confidence": 0.95}]}, "f")
    assert stats.edges_queued == 1


def test_store_is_idempotent(seeded):
    store_extraction(seeded, PAYLOAD, "f.md")
    first = seeded.stats()
    store_extraction(seeded, PAYLOAD, "f.md")
    assert seeded.stats() == first


class DupEverything:
    def __init__(self, target):
        self.target = target

    def find_duplicate(self, db, node_type, title, body):
        return self.target


def test_pluggable_deduper_merges_near_duplicates(seeded):
    target = seeded.upsert_node("story_thread", "Four cities, one Friday")
    stats = store_extraction(seeded, PAYLOAD, "f.md", deduper=DupEverything(target))
    assert stats.nodes_created == 0 and seeded.find_node("story_thread", "The 4-city Friday") is None


def test_extract_document_with_mock_client(seeded, tmp_path):
    doc = tmp_path / "ep.md"
    doc.write_text("# Ep\nLina is alone in a new city.")
    client = FakeClient([json.dumps(PAYLOAD)])
    stats = extract_document(seeded, client, doc, "marketing:ep.md")
    assert stats.nodes_created == 1 and "Lonely Lina" in client.prompts[0]


def test_extract_document_records_cost_job(seeded, tmp_path):
    doc = tmp_path / "ep.md"
    doc.write_text("text")
    extract_document(seeded, FakeClient([json.dumps(PAYLOAD)]), doc, "x")
    assert seeded.conn.execute("SELECT status FROM jobs").fetchone()["status"] == "done"


def test_extract_document_survives_bad_json(seeded, tmp_path):
    doc = tmp_path / "ep.md"
    doc.write_text("text")
    stats = extract_document(seeded, FakeClient(["not json"]), doc, "x")
    assert stats.dropped and seeded.conn.execute("SELECT status FROM jobs").fetchone()["status"] == "failed"


def test_extract_document_respects_daily_cap(seeded, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WMV_DAILY_USD_CAP", 0.0)
    doc = tmp_path / "ep.md"
    doc.write_text("text")
    with pytest.raises(RuntimeError, match="WMV_DAILY_USD_CAP"):
        extract_document(seeded, FakeClient([]), doc, "x")


def test_chunk_text_splits_long_documents():
    chunks = chunk_text("# A\n" + "x" * 50 + "\n# B\n" + "y" * 50, limit=60)
    assert len(chunks) >= 2 and all(len(c) <= 60 for c in chunks)


def test_build_prompt_lists_known_titles(seeded):
    assert "[persona] Lonely Lina" in build_prompt(seeded, "doc", "src")


def test_default_prose_sources_skip_readme_and_dump(sources):
    names = [p.name for p in default_prose_sources(sources.marketing_root)]
    assert names and "README.md" not in names and not any("NOTEBOOKLM" in n.upper() for n in names)
