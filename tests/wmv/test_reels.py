"""Saved reels page: importer (read-only, idempotent, refreshes from a newer source), thumbnails + their
traversal guard, the /api/reels filters and detail, pending-link seeding, and copy-button dedupe."""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import config, jobs, reel_groups, reels
from reels_kg.wmv.db import WMVDB
from reels_kg.wmv.ingest_reels import import_reels

from .content_helpers import mock_providers  # noqa: F401

BEARER = {"Authorization": "Bearer test-token-123"}
HAS_FFMPEG = shutil.which("ffmpeg") is not None

SOURCE_SCHEMA = """
CREATE TABLE reels (id INTEGER PRIMARY KEY, url TEXT, shortcode TEXT, display_name TEXT, local_path TEXT,
  duration_seconds REAL, categorization TEXT, analysis_json TEXT, status TEXT, created_at TEXT, analyzed_at TEXT,
  hook_text TEXT, post_type TEXT, image_count INTEGER);
CREATE TABLE reel_entities (id INTEGER PRIMARY KEY, name TEXT, entity_type TEXT, properties TEXT DEFAULT '{}',
  mention_count INTEGER);
CREATE TABLE reel_edges (id INTEGER PRIMARY KEY, source_type TEXT, source_id INTEGER, target_type TEXT,
  target_id INTEGER, edge_type TEXT, weight REAL);
"""


def _cat(category: str, rating: int, **extra) -> str:
    return json.dumps({"content_category": category, "hook_rating": rating, "hook_description": f"{category} hook",
                       "target_audience": "founders", "pacing": "fast", "visual_quality": 4, **extra})


def _analysis(topic: str) -> str:
    dna = "```json\n" + json.dumps({"topic": topic, "niche": "AI tools", "hook": {"type": "bold_claim"}}) + "\n```"
    return json.dumps({"sections": {"transcript": {"text": f"[00:00] all about {topic}"},
                                    "audit": {"text": "**Hook: 9/10** strong"}, "content_dna": {"text": dna},
                                    "display_name_gen": {"text": "ignored"}}})


def _reel(rid, code, name, category, rating, created, post_type="reel", status="extracted", local_path=None,
          url=None) -> tuple:
    url = url or (f"https://www.instagram.com/p/{code}/" if post_type == "carousel"
                  else f"https://www.instagram.com/reel/{code}/")
    return (rid, url, code, name, local_path, 30.0, _cat(category, rating), _analysis(name), status, created,
            created, f"{name} hook text", post_type, 5 if post_type == "carousel" else 0)


BASE_REELS = [
    _reel(1, "AAA111", "claude-techniques", "tutorial", 5, "2026-04-17T10:00:00Z"),
    _reel(2, "BBB222", "figma-crash-news", "news", 3, "2026-04-18T10:00:00Z"),
    _reel(3, "CCC333", "memory-carousel", "tutorial", 4, "2026-04-19T10:00:00Z", post_type="carousel"),
    _reel(4, "DDD444", None, "", 0, "2026-04-20T10:00:00Z", status="pending"),
]


def make_source(path: Path, rows: list[tuple]) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(SOURCE_SCHEMA)
    conn.executemany(f"INSERT INTO reels VALUES ({','.join('?' * 14)})", rows)
    conn.executemany("INSERT INTO reel_entities(id, name, entity_type, mention_count) VALUES(?,?,?,?)",
                     [(1, "question hook", "hook_type", 3), (2, "Claude", "tool", 9), (3, "5", "text_overlay", 1)])
    conn.executemany("INSERT INTO reel_edges(source_type, source_id, target_type, target_id, edge_type, weight) "
                     "VALUES('reel',?,'entity',?,'features',?)", [(1, 1, 0.9), (1, 2, 1.0), (1, 3, 1.0), (2, 1, 0.5)])
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def source(tmp_path: Path) -> Path:
    return make_source(tmp_path / "brain.sqlite", BASE_REELS)


def _reel_nodes(db: WMVDB) -> dict[str, dict]:
    out = {}
    for r in db.conn.execute("SELECT * FROM nodes WHERE type='reel'"):
        meta = json.loads(r["meta_json"])
        out[meta["shortcode"]] = {"id": r["id"], "title": r["title"], "meta": meta}
    return out


# ── Importer ──

def test_import_carries_page_fields_into_meta(db, source):
    result = import_reels(db, source)
    assert result == {"reels": 3, "entities": 1, "edges": 2, "pending": 1}
    meta = _reel_nodes(db)["AAA111"]["meta"]
    assert meta["url"] == "https://www.instagram.com/reel/AAA111/"
    assert meta["display_name"] == "claude-techniques" and meta["post_type"] == "reel"
    assert meta["saved_at"] == "2026-04-17T10:00:00Z" and meta["hook_text"] == "claude-techniques hook text"
    assert (meta["category"], meta["hook_rating"], meta["pacing"], meta["visual_quality"]) == ("tutorial", 5, "fast", 4)
    assert meta["target_audience"] == "founders" and meta["hook_description"] == "tutorial hook"
    assert meta["topic"] == "claude-techniques" and meta["hook_type"] == "bold_claim"
    assert "claude-techniques" in meta["summary"]
    assert [a["name"] for a in meta["analysis"]] == ["transcript", "audit", "content_dna"]
    assert [e["name"] for e in meta["entities"]] == ["Claude", "question hook"]  # text overlays dropped


def test_blank_categorization_is_filled_from_the_analysis_section(db, tmp_path):
    """Old rows have an all-empty categorization column; the categorize section (even cut off) has the answer."""
    blank = json.dumps({"content_category": "", "hook_description": "", "hook_rating": 0, "has_face": False})
    cut_off = '```json\n{\n  "content_category": "listicle",\n  "hook_description": "Big \\"bold\\" text",\n  "hook_rating": 4,\n  "text_ov'
    row = list(_reel(1, "AAA111", "x", "", 0, "2026-04-17T10:00:00Z"))
    row[6] = blank
    row[7] = json.dumps({"sections": {"categorize": {"text": cut_off}}})
    import_reels(db, make_source(tmp_path / "blank.sqlite", [tuple(row)]))
    meta = _reel_nodes(db)["AAA111"]["meta"]
    assert (meta["category"], meta["hook_rating"], meta["hook_description"]) == ("listicle", 4, 'Big "bold" text')


def test_import_is_idempotent(db, source):
    import_reels(db, source)
    before = (db.stats(), _reel_nodes(db))
    second = import_reels(db, source)
    assert second["pending"] == 0
    assert (db.stats(), _reel_nodes(db)) == before


def test_reimport_from_newer_source_updates_and_adds(db, source, tmp_path):
    import_reels(db, source)
    old = _reel_nodes(db)
    newer = list(BASE_REELS)
    newer[0] = _reel(1, "AAA111", "claude-techniques-v2", "workflow", 2, "2026-04-17T10:00:00Z")
    newer.append(_reel(9, "EEE555", "brand-new-reel", "news", 4, "2026-05-01T10:00:00Z"))
    result = import_reels(db, make_source(tmp_path / "brain-newer.sqlite", newer))
    assert result["reels"] == 4
    now = _reel_nodes(db)
    assert set(now) == {"AAA111", "BBB222", "CCC333", "EEE555"}
    assert now["AAA111"]["id"] == old["AAA111"]["id"]  # same node, refreshed in place
    assert now["AAA111"]["title"] == "claude-techniques-v2 (AAA111)"
    assert (now["AAA111"]["meta"]["category"], now["AAA111"]["meta"]["hook_rating"]) == ("workflow", 2)


def test_import_matches_existing_node_by_url(db, source):
    """A reel node the copier made first (same url, different title) is updated, not duplicated."""
    db.upsert_node("reel", "@someone (AAA111)", meta={"url": "https://www.instagram.com/reel/AAA111/"})
    import_reels(db, source)
    assert sum(1 for r in db.conn.execute("SELECT meta_json FROM nodes WHERE type='reel'")
               if "AAA111" in r[0]) == 1


def test_import_never_writes_the_source(db, source):
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    import_reels(db, source)
    import_reels(db, source)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest


# ── Pending links ──

def test_pending_links_are_seeded_once(db):
    reels.ensure_schema(db)
    urls = [r["url"] for r in db.conn.execute("SELECT url FROM pending_links ORDER BY id")]
    assert urls == list(reels.SEED_PENDING)
    db.conn.execute("DELETE FROM pending_links WHERE url=?", (reels.SEED_PENDING[0],))
    db.conn.commit()
    reels.ensure_schema(db)
    assert db.conn.execute("SELECT COUNT(*) FROM pending_links").fetchone()[0] == 3  # a deleted seed stays gone


def test_pending_copy_support_by_kind(db):
    pending = {p["url"]: p for p in reels.list_pending(db)}
    carousel = pending["https://www.instagram.com/p/DWDnCHVkrqR/"]
    assert carousel["post_type"] == "carousel"
    assert carousel["copy"] == {"supported": False, "reason": "carousel — not supported yet", "ref": None}
    assert pending["https://www.instagram.com/reel/DYnNdmBvMp6/"]["copy"]["supported"] is True
    tweet = pending["https://x.com/karpathy/status/2039805659525644595"]
    assert tweet["post_type"] == "tweet" and tweet["copy"]["supported"] is True


def test_importer_adds_unanalysed_reels_to_pending_and_hides_them_once_analysed(db, source, tmp_path):
    import_reels(db, source)
    assert "https://www.instagram.com/reel/DDD444/" in [p["url"] for p in reels.list_reels(db)["pending"]]
    analysed = [*BASE_REELS[:3], _reel(4, "DDD444", "now-analysed", "news", 4, "2026-04-20T10:00:00Z")]
    import_reels(db, make_source(tmp_path / "brain-2.sqlite", analysed))
    listing = reels.list_reels(db)
    assert "https://www.instagram.com/reel/DDD444/" not in [p["url"] for p in listing["pending"]]
    assert "DDD444" in [r["shortcode"] for r in listing["reels"]]


# ── API ──

@pytest.fixture
def client(wmv_config, mock_providers, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(config, "WMV_WORKER", False)
    monkeypatch.setattr(config, "WMV_REEL_THUMBS_DIR", tmp_path / "thumbs")
    with TestClient(app, base_url="http://testserver") as c:
        yield c


@pytest.fixture
def imported(client, source) -> dict[str, dict]:
    db = WMVDB(config.WMV_DB_PATH)
    try:
        import_reels(db, source)
        return _reel_nodes(db)
    finally:
        db.close()


def _codes(res) -> list[str]:
    assert res.status_code == 200, res.text
    return [r["shortcode"] for r in res.json()["reels"]]


def test_reels_page_and_api_need_auth(client):
    assert client.get("/wmv/reels", follow_redirects=False).status_code == 303
    assert client.get("/wmv/api/reels").status_code == 401
    assert client.get("/wmv/media/reel-thumbs/AAA111.jpg").status_code == 401


def test_reels_page_renders_for_a_session(client):
    assert client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False).status_code == 303
    res = client.get("/wmv/reels")
    assert res.status_code == 200 and "WMV Reels" in res.text and res.headers["x-frame-options"] == "DENY"


def test_reels_default_sort_is_newest_saved(client, imported):
    assert _codes(client.get("/wmv/api/reels", headers=BEARER)) == ["CCC333", "BBB222", "AAA111"]


def test_reels_sort_by_rating(client, imported):
    assert _codes(client.get("/wmv/api/reels?sort=rating", headers=BEARER)) == ["AAA111", "CCC333", "BBB222"]


def test_reels_unknown_sort_is_rejected(client, imported):
    assert client.get("/wmv/api/reels?sort=views", headers=BEARER).status_code == 422


@pytest.mark.parametrize("query, expected", [
    ("category=tutorial", ["CCC333", "AAA111"]),
    ("post_type=carousel", ["CCC333"]),
    ("category=tutorial&post_type=reel", ["AAA111"]),
    ("q=FIGMA", ["BBB222"]),
    ("q=claude", ["AAA111"]),  # entity names are searchable too
    ("q=figma+tutorial", []),
])
def test_reels_filters(client, imported, query, expected):
    assert _codes(client.get(f"/wmv/api/reels?{query}", headers=BEARER)) == expected


def test_reels_facets_and_card_fields(client, imported):
    data = client.get("/wmv/api/reels", headers=BEARER).json()
    assert data["total"] == 3
    assert data["categories"] == [{"name": "tutorial", "count": 2}, {"name": "news", "count": 1}]
    assert {t["name"] for t in data["post_types"]} == {"reel", "carousel"}
    card = next(r for r in data["reels"] if r["shortcode"] == "AAA111")
    assert card["title"] == "Claude techniques" and card["hook_rating"] == 5 and card["category"] == "tutorial"
    assert card["url"] == "https://www.instagram.com/reel/AAA111/" and card["thumb"] is None
    assert card["copy"] == {"supported": True, "reason": "", "ref": None}
    carousel = next(r for r in data["reels"] if r["shortcode"] == "CCC333")
    assert carousel["copy"]["supported"] is False and "carousel" in carousel["copy"]["reason"]


def test_reels_are_placed_in_use_groups_by_keyword_when_not_reviewed(client, imported):
    data = client.get("/wmv/api/reels", headers=BEARER).json()
    card = next(r for r in data["reels"] if r["shortcode"] == "AAA111")
    assert (card["group"], card["group_label"], card["also_groups"]) == ("ai_skills", "AI Skills & Tools", [])


def test_reels_group_filter_returns_only_that_group(client, imported):
    assert _codes(client.get("/wmv/api/reels?group=ai_skills", headers=BEARER)) == ["AAA111"]


def test_reels_group_facets_keep_page_order_and_count_matches(client, imported):
    groups = client.get("/wmv/api/reels", headers=BEARER).json()["groups"]
    assert groups[0]["name"] == "ai_skills"
    assert next(g for g in groups if g["name"] == "ai_skills")["count"] == 1


def test_reel_groups_reviewed_placement_beats_keywords():
    code, group = "DfSbF3njB1z", "marketing"
    assert reel_groups.place(code, "claude claude claude") == reel_groups.Placement(group, (), True)


def test_reel_groups_secondary_group_is_kept():
    pistachio = json.loads(reel_groups.USES_PATH.read_text())["categories"]["marketing"]["reels"]
    code = next(r["shortcode"] for r in pistachio if r["also"] == ["wmv_ideas"])
    assert reel_groups.place(code, "").also == ("wmv_ideas",)


@pytest.mark.parametrize("text, expected", [
    ("a guide to dubai nightlife", "wmv_ideas"),
    ("talking head zoom cuts", "visual_style"),
    ("loading bar retention trick", "reel_structure"),
    ("ugc ad formats for brands", "marketing"),
    ("claude code memory", "ai_skills"),
    ("pre-seed startup funding", "startup_ai"),
    ("a video of a cat", reel_groups.UNSORTED),
    ("", reel_groups.UNSORTED),
])
def test_reel_groups_keyword_fallback(text, expected):
    placement = reel_groups.place("not-reviewed", text)
    assert (placement.group, placement.reviewed) == (expected, False)


def test_reel_groups_cover_every_reviewed_reel_once():
    data = json.loads(reel_groups.USES_PATH.read_text())["categories"]
    codes = [r["shortcode"] for v in data.values() for r in v["reels"]]
    assert len(codes) == len(set(codes)) == sum(v["count"] for v in data.values())


def test_reel_detail_has_analysis_entities_and_mind_map_links(client, imported):
    node = imported["AAA111"]
    res = client.get(f"/wmv/api/reels/{node['id']}", headers=BEARER)
    assert res.status_code == 200
    data = res.json()
    assert data["hook_description"] == "tutorial hook" and data["target_audience"] == "founders"
    assert [a["name"] for a in data["analysis"]] == ["transcript", "audit", "content_dna"]
    assert [e["name"] for e in data["entities"]] == ["Claude", "question hook"]
    assert [(n["type"], n["title"]) for n in data["related"]] == [("structure", "Question or direct address")]
    assert data["related"][0]["href"] == f"./#node={data['related'][0]['id']}"
    assert data["node_href"] == f"./#node={node['id']}"


def test_reel_detail_404_for_unknown_or_non_reel_nodes(client, imported):
    assert client.get("/wmv/api/reels/99999", headers=BEARER).status_code == 404
    db = WMVDB(config.WMV_DB_PATH)
    structure_id = db.find_node("structure", "Question or direct address")["id"]
    db.close()
    assert client.get(f"/wmv/api/reels/{structure_id}", headers=BEARER).status_code == 404


# ── Copy-button dedupe ──

def _drain() -> None:
    db = WMVDB(config.WMV_DB_PATH)
    try:
        jobs.drain(db)
    finally:
        db.close()


def test_copy_links_to_existing_ref_then_script(client, imported):
    url = "https://www.instagram.com/reel/AAA111/"
    queued = client.post("/wmv/api/ingest/reel", json={"url": url}, headers=BEARER)
    assert queued.status_code == 202
    card = next(r for r in client.get("/wmv/api/reels", headers=BEARER).json()["reels"] if r["shortcode"] == "AAA111")
    ref = card["copy"]["ref"]
    assert ref["ref_id"] == queued.json()["ref_id"] and ref["status"] == "queued" and ref["script_id"] is None
    _drain()
    card = next(r for r in client.get("/wmv/api/reels", headers=BEARER).json()["reels"] if r["shortcode"] == "AAA111")
    ref = card["copy"]["ref"]
    assert ref["status"] == "blueprinted" and ref["script_id"] is not None
    # The blueprint reused the imported reel node rather than making a second one.
    db = WMVDB(config.WMV_DB_PATH)
    assert db.conn.execute("SELECT COUNT(*) FROM nodes WHERE type='reel'").fetchone()[0] == 3
    db.close()


def test_copy_dedupe_matches_url_variants(client, imported):
    client.post("/wmv/api/ingest/reel", json={"url": "https://instagram.com/reel/BBB222?igsh=abc"}, headers=BEARER)
    card = next(r for r in client.get("/wmv/api/reels", headers=BEARER).json()["reels"] if r["shortcode"] == "BBB222")
    assert card["copy"]["ref"] is not None


def test_pending_link_shows_its_ref_after_copy(client, imported):
    url = "https://www.instagram.com/reel/DYnNdmBvMp6/"
    client.post("/wmv/api/ingest/reel", json={"url": url}, headers=BEARER)
    pending = {p["url"]: p for p in client.get("/wmv/api/reels", headers=BEARER).json()["pending"]}
    assert pending[url]["copy"]["ref"]["status"] == "queued"


# ── Ideas made from a reel ──

def _make_idea(title: str, reel_node: int | None = None, ref_id: int | None = None, outputs: int = 0) -> int:
    from reels_kg.wmv import ideas_store

    db = WMVDB(config.WMV_DB_PATH)
    try:
        idea = ideas_store.create_idea(db, title, content_type="carousel")
        idea_id = idea if isinstance(idea, int) else idea["id"]
        ideas_store.link_reel(db, idea_id, reel_node_id=reel_node, ref_id=ref_id)
        for n in range(outputs):
            ideas_store.add_output(db, idea_id, "carousel", f"{title.lower().replace(' ', '-')}-{n}", city="dubai")
        return idea_id
    finally:
        db.close()


def test_reel_cards_and_detail_list_the_ideas_drawn_from_them(client, imported):
    node = imported["AAA111"]["id"]
    made = _make_idea("Nobody picks the place", reel_node=node, outputs=1)
    _make_idea("Elsewhere", reel_node=imported["BBB222"]["id"])
    cards = {r["shortcode"]: r for r in client.get("/wmv/api/reels", headers=BEARER).json()["reels"]}
    ideas = cards["AAA111"]["ideas"]
    assert [i["id"] for i in ideas] == [made] and ideas[0]["code"].startswith("I-") and ideas[0]["title"] == "Nobody picks the place"
    assert ideas[0]["outputs"][0]["legacy_code"].startswith("C-") and ideas[0]["outputs"][0]["code"].endswith(".1") and ideas[0]["outputs"][0]["kind"] == "carousel"
    assert [i["title"] for i in cards["BBB222"]["ideas"]] == ["Elsewhere"] and cards["CCC333"]["ideas"] == []
    detail = client.get(f"/wmv/api/reels/{node}", headers=BEARER).json()
    assert [i["id"] for i in detail["ideas"]] == [made]


def test_ideas_are_also_found_through_the_ref_of_a_reel_node(client, imported):
    client.post("/wmv/api/ingest/reel", json={"url": "https://www.instagram.com/reel/AAA111/"}, headers=BEARER)
    db = WMVDB(config.WMV_DB_PATH)
    ref = db.conn.execute("SELECT id FROM refs ORDER BY id DESC LIMIT 1").fetchone()["id"]
    db.conn.execute("UPDATE refs SET meta_json=json_set(meta_json, '$.reel_node_id', ?) WHERE id=?",
                    (imported["AAA111"]["id"], ref))
    db.conn.commit()
    db.close()
    idea = _make_idea("Via the ref", ref_id=ref)
    card = next(r for r in client.get("/wmv/api/reels", headers=BEARER).json()["reels"] if r["shortcode"] == "AAA111")
    assert idea in [i["id"] for i in card["ideas"]]


def test_rejected_ideas_are_not_listed_on_a_reel(client, imported):
    from reels_kg.wmv import ideas_store

    node = imported["AAA111"]["id"]
    idea = _make_idea("Gone", reel_node=node)
    db = WMVDB(config.WMV_DB_PATH)
    ideas_store.delete_idea(db, idea)
    db.close()
    card = next(r for r in client.get("/wmv/api/reels", headers=BEARER).json()["reels"] if r["shortcode"] == "AAA111")
    assert card["ideas"] == []


def test_reel_is_done_only_when_an_idea_from_it_has_an_output(client, imported):
    made = _make_idea("Made one", reel_node=imported["AAA111"]["id"], outputs=2)
    _make_idea("Only an idea", reel_node=imported["BBB222"]["id"])
    cards = {r["shortcode"]: r for r in client.get("/wmv/api/reels", headers=BEARER).json()["reels"]}
    done = cards["AAA111"]
    assert done["done"] is True and done["done_link"].startswith("library#") and done["done_link"].endswith(".2")
    assert done["done_idea"] == done["ideas"][0]["code"] and done["ideas"][0]["id"] == made
    assert cards["BBB222"]["done"] is False and cards["BBB222"]["done_link"] == "" and cards["CCC333"]["done"] is False


def test_done_filter_and_counts_split_the_reels(client, imported):
    _make_idea("Made one", reel_node=imported["AAA111"]["id"], outputs=1)
    every = client.get("/wmv/api/reels", headers=BEARER).json()
    yes = client.get("/wmv/api/reels?done=yes", headers=BEARER).json()
    no = client.get("/wmv/api/reels?done=no", headers=BEARER).json()
    assert [r["shortcode"] for r in yes["reels"]] == ["AAA111"]
    assert "AAA111" not in [r["shortcode"] for r in no["reels"]] and len(yes["reels"]) + len(no["reels"]) == len(every["reels"])
    assert every["done_counts"] == {"yes": 1, "no": every["total"] - 1}


def test_done_filter_rejects_other_values(client, imported):
    assert client.get("/wmv/api/reels?done=maybe", headers=BEARER).status_code == 422


def test_reels_page_has_the_done_badge_and_filter(client):
    html = client.get("/wmv/reels", headers=BEARER).text
    assert "r.done_link" in html and "'Not done'" in html and "'sort', 'done'" in html


def test_library_idea_summary_links_back_to_the_source_reel(client, imported):
    from reels_kg.wmv import library

    node = imported["AAA111"]["id"]
    with_reel = _make_idea("From a reel", reel_node=node)
    without = _make_idea("From nowhere")
    db = WMVDB(config.WMV_DB_PATH)
    try:
        out = library._idea_summaries(db, {with_reel, without})
    finally:
        db.close()
    assert out[with_reel]["reel"] == f"reels#{node}" and out[without]["reel"] == ""


# ── Thumbnails ──

@pytest.fixture
def thumbs(client, tmp_path) -> Path:
    d = config.WMV_REEL_THUMBS_DIR
    d.mkdir(parents=True)
    (d / "AAA111.jpg").write_bytes(b"\xff\xd8thumb")
    (tmp_path / "secret.jpg").write_bytes(b"outside the thumbs")
    return d


def test_thumb_is_served_and_listed(client, imported, thumbs):
    res = client.get("/wmv/media/reel-thumbs/AAA111.jpg", headers=BEARER)
    assert res.status_code == 200 and res.content == b"\xff\xd8thumb" and res.headers["content-type"] == "image/jpeg"
    card = next(r for r in client.get("/wmv/api/reels", headers=BEARER).json()["reels"] if r["shortcode"] == "AAA111")
    assert card["thumb"] == "media/reel-thumbs/AAA111.jpg"


@pytest.mark.parametrize("name", [
    "..%2Fsecret.jpg", "%2E%2E%2Fsecret.jpg", "..secret.jpg", "a..jpg", ".hidden.jpg", "AAA111.png",
    "%2Fetc%2Fpasswd", "nope.jpg",
])
def test_thumb_traversal_and_unknown_names_are_404(client, thumbs, name):
    assert client.get(f"/wmv/media/reel-thumbs/{name}", headers=BEARER).status_code == 404


def test_thumb_path_segments_never_reach_outside(client, thumbs):
    res = client.get("/wmv/media/reel-thumbs/../secret.jpg", headers=BEARER)
    assert res.status_code == 404 and b"outside the thumbs" not in res.content


def test_thumb_symlink_escaping_dir_is_refused(thumbs, tmp_path):
    (thumbs / "link.jpg").symlink_to(tmp_path / "secret.jpg")
    assert reels.thumb_path("link.jpg") is None
    assert reels.thumb_path("AAA111.jpg") == (thumbs / "AAA111.jpg").resolve()


def _make_jpg(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=red:s=720x900", "-frames:v", "1",
                    str(path)], check=True, timeout=30)


def test_find_media_prefers_local_path_then_each_dir(tmp_path):
    own = tmp_path / "own" / "X1.mp4"
    own.parent.mkdir()
    own.write_bytes(b"v")
    second = tmp_path / "b" / "X2"
    second.mkdir(parents=True)
    for n in (10, 2, 1):
        (second / f"X2_{n}.jpg").write_bytes(b"i")
    (tmp_path / "a").mkdir()
    dirs = [tmp_path / "a", tmp_path / "b"]
    assert reels.find_media("X1", str(own), dirs) == own
    assert reels.find_media("X2", "/nowhere/X2.mp4", dirs) == second / "X2_1.jpg"  # first slide, natural order
    assert reels.find_media("X3", None, dirs) is None


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_make_thumbs_writes_360px_jpgs_and_skips_existing(db, source, tmp_path):
    import_reels(db, source)
    _make_jpg(tmp_path / "videos" / "CCC333" / "CCC333_1.jpg")  # carousel image folder
    out = tmp_path / "thumbs"
    first = reels.make_thumbs(db, [tmp_path / "missing-dir", tmp_path / "videos"], out)
    assert first["made"] == 1 and sorted(first["missing"]) == ["AAA111", "BBB222"]
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width", "-of", "csv=p=0",
                            str(out / "CCC333.jpg")], capture_output=True, text=True, check=True)
    assert probe.stdout.strip() == "360"
    assert reels.make_thumbs(db, [tmp_path / "videos"], out)["skipped"] == 1


def test_kronus_sync_imports_only_when_the_source_changes(db, source):
    import os

    from reels_kg.wmv.jobs import sync_kronus_reels

    first = sync_kronus_reels(db, source)
    assert first and first["reels"] > 0
    assert sync_kronus_reels(db, source) is None  # unchanged file → no re-import
    st = source.stat()
    os.utime(source, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert sync_kronus_reels(db, source) is not None


def test_kronus_sync_is_off_without_a_watch_path(db, monkeypatch):
    from reels_kg.wmv import config
    from reels_kg.wmv.jobs import sync_kronus_reels

    monkeypatch.setattr(config, "WMV_REELS_WATCH_DB", "")
    assert sync_kronus_reels(db) is None


def test_reels_page_makes_ideas_instead_of_copying(client):
    client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False)
    html = client.get("/wmv/reels").text
    assert "Make an idea from this" in html and "Copy for WMV" not in html
    assert "ideas?new=reel&" in html and "'ideas#script=' + copy.ref.script_id" in html and "Ideas from this reel" in html


def test_mind_map_page_shows_page_links_stage_and_made_outputs(client):
    client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False)
    html = client.get("/wmv/").text
    assert "page_links" in html and "Made from this" in html and "function stageColour" in html
    assert "Green ring" in html and "Cyan ring" in html and "Or set it up on the Ideas page" in html
    assert "angle_id" in html or "_id'" in html
