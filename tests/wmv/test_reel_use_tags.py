"""Use tags on the Reels page (recreate / inspiration / skill / reference) and the Viral badge."""
from __future__ import annotations

import pytest

from reels_kg.wmv import config, reel_use_tags
from reels_kg.wmv.db import WMVDB

from .content_helpers import mock_providers  # noqa: F401
from .test_reels import BEARER, client, imported, source  # noqa: F401

VIRAL_CODE = "AAA111"


def _reels(client, query: str = "") -> dict:  # noqa: F811
    res = client.get(f"/wmv/api/reels{query}", headers=BEARER)
    assert res.status_code == 200, res.text
    return res.json()


def _by_code(client, query: str = "") -> dict[str, dict]:  # noqa: F811
    return {r["shortcode"]: r for r in _reels(client, query)["reels"]}


@pytest.fixture
def viral_find(imported) -> str:  # noqa: F811
    db = WMVDB(config.WMV_DB_PATH)
    try:
        db.conn.execute(
            "INSERT INTO viral_finds(shortcode, handle, url, views, median_views, sample, score) VALUES(?,?,?,?,?,?,?)",
            (VIRAL_CODE, "timeoutdubai", f"https://www.instagram.com/reel/{VIRAL_CODE}/", 400000, 50000.0, 12, 8.0))
        db.conn.commit()
    finally:
        db.close()
    return VIRAL_CODE


def test_resolve_prefers_page_tag_then_reviewed_then_defaults(monkeypatch):
    monkeypatch.setattr(reel_use_tags, "_reviewed", lambda: {"REV1": "inspiration"})
    assert reel_use_tags.resolve("REV1", "ai_skills", {"REV1": "recreate"}) == ("recreate", "you")
    assert reel_use_tags.resolve("REV1", "ai_skills", {}) == ("inspiration", "reviewed")
    assert reel_use_tags.resolve("NEW1", "ai_skills", {}) == ("skill", "auto")
    assert reel_use_tags.resolve("NEW1", "unsorted", {}, viral=True) == ("recreate", "auto")
    assert reel_use_tags.resolve("NEW1", "unsorted", {}) == (reel_use_tags.UNTAGGED, "")
    assert reel_use_tags.resolve(None, "unsorted", {"": "skill"}) == (reel_use_tags.UNTAGGED, "")


def test_reviewed_file_only_holds_known_tags_and_no_duplicates():
    import json
    tags = json.loads(reel_use_tags.TAGS_PATH.read_text(encoding="utf-8"))["tags"]
    codes = [code for group in tags.values() for code in group]
    assert set(tags) <= set(reel_use_tags.USES)
    assert len(codes) == len(set(codes))


def test_every_reel_card_carries_a_use_tag(client, imported):  # noqa: F811
    data = _reels(client)
    assert all(r["use"] in reel_use_tags.labels() and r["use_label"] for r in data["reels"])
    assert sum(u["count"] for u in data["uses"] if u["name"] != "viral") == data["total"]


def test_tag_set_on_the_page_wins_and_filters(client, imported):  # noqa: F811
    node_id = imported["BBB222"]["id"]
    res = client.post(f"/wmv/api/reels/{node_id}/use", json={"use": "Recreate"}, headers=BEARER)
    assert res.status_code == 200 and res.json()["use"] == "recreate" and res.json()["use_source"] == "you"
    assert "BBB222" in _by_code(client, "?use=recreate")
    assert "BBB222" not in _by_code(client, "?use=reference")


def test_clearing_a_tag_goes_back_to_the_default(client, imported):  # noqa: F811
    node_id = imported["BBB222"]["id"]
    before = _by_code(client)["BBB222"]["use"]
    client.post(f"/wmv/api/reels/{node_id}/use", json={"use": "reference"}, headers=BEARER)
    res = client.post(f"/wmv/api/reels/{node_id}/use", json={"use": ""}, headers=BEARER)
    assert res.json()["use"] == before and res.json()["use_source"] != "you"


def test_unknown_tag_and_unknown_reel_are_rejected(client, imported):  # noqa: F811
    node_id = imported["BBB222"]["id"]
    assert client.post(f"/wmv/api/reels/{node_id}/use", json={"use": "banana"}, headers=BEARER).status_code == 400
    assert client.post("/wmv/api/reels/999999/use", json={"use": "skill"}, headers=BEARER).status_code == 404
    assert client.post(f"/wmv/api/reels/{node_id}/use", json={"use": "skill"}).status_code == 401


def test_viral_find_gets_the_viral_badge_and_filter(client, viral_find):  # noqa: F811
    cards = _by_code(client)
    assert cards[viral_find]["viral"] == {"handle": "timeoutdubai", "views": 400000, "median_views": 50000.0, "score": 8.0}
    assert all(card["viral"] is None for code, card in cards.items() if code != viral_find)
    assert list(_by_code(client, "?use=viral")) == [viral_find]
    assert next(u for u in _reels(client)["uses"] if u["name"] == "viral")["count"] == 1


def test_viral_find_keeps_a_use_tag_as_well(client, viral_find):  # noqa: F811
    assert _by_code(client)[viral_find]["use"] in reel_use_tags.USES


def test_search_finds_reels_by_tag_word(client, viral_find):  # noqa: F811
    assert list(_by_code(client, "?q=viral")) == [viral_find]


def test_reels_page_has_the_tag_controls(client):  # noqa: F811
    client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False)
    html = client.get("/wmv/reels").text
    assert 'id="usechips"' in html and "function usePicker" in html and "× normal" in html


# ── Skills made from reels ──

def test_skill_catalogue_file_is_consistent():
    import json
    from reels_kg.wmv import reel_skills
    data = json.loads(reel_skills.SKILLS_PATH.read_text(encoding="utf-8"))
    names = [s["name"] for s in data["skills"]]
    assert len(names) == len(set(names))
    assert all(s["category"] in data["categories"] and s["what"] and s["reels"] for s in data["skills"])


def test_reel_cards_list_their_skills_and_filter_by_skill(client, imported, monkeypatch):  # noqa: F811
    from reels_kg.wmv import reel_skills
    fake = {"version": 1, "categories": {"hooks": "Hooks"}, "skills": [
        {"name": "hook-craft", "category": "hooks", "what": "Writes hooks.", "reels": ["BBB222", "ZZZ999"]}]}
    monkeypatch.setattr(reel_skills, "_data", lambda: fake)
    reel_skills._by_reel.cache_clear()
    try:
        data = _reels(client)
        cards = {r["shortcode"]: r for r in data["reels"]}
        assert [s["name"] for s in cards["BBB222"]["skills"]] == ["hook-craft"] and cards["AAA111"]["skills"] == []
        assert cards["BBB222"]["skills"][0]["category_label"] == "Hooks"
        assert data["skill_catalog"] == [{"name": "hooks", "label": "Hooks", "skills": [
            {"name": "hook-craft", "what": "Writes hooks.", "count": 1}]}]
        assert list(_by_code(client, "?skill=hook-craft")) == ["BBB222"]
        assert list(_by_code(client, "?skill=nope")) == []
        assert list(_by_code(client, "?q=hook-craft")) == ["BBB222"]
    finally:
        reel_skills._by_reel.cache_clear()


def test_reels_page_has_the_skills_block(client):  # noqa: F811
    client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False)
    html = client.get("/wmv/reels").text
    assert 'id="skillcat"' in html and "function renderSkills" in html
