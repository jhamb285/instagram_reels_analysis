"""/wmv idea routes: auth, discover (mock LLM), list, feedback, gap grid, weights, pages."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import config
from reels_kg.wmv.db import WMVDB
from tests.wmv.ideas_fixtures import build_mini_graph, no_sources  # noqa: F401

BEARER = {"Authorization": "Bearer test-token-123"}


@pytest.fixture
def graph(wmv_config, no_sources, monkeypatch):
    monkeypatch.setattr(config, "MOCK_PROVIDERS", True)
    db = WMVDB(config.WMV_DB_PATH)
    db.migrate()
    g = build_mini_graph(db)
    db.close()
    return g


@pytest.fixture
def client(graph):
    with TestClient(app, base_url="http://testserver") as c:
        yield c


def _discover(client, **body):
    return client.post("/wmv/api/ideas/discover", json={"n": 3, "seed": 1, **body}, headers=BEARER)


def test_discover_requires_auth(client):
    assert client.post("/wmv/api/ideas/discover", json={}).status_code == 401


def test_discover_returns_ideas_with_mock(client):
    res = _discover(client)
    assert res.status_code == 200 and len(res.json()["ideas"]) == 3


def test_discover_with_pair_filter(client, graph):
    body = _discover(client, angle_id=graph["A2"], persona_id=graph["lina"]).json()
    assert all({graph["A2"], graph["lina"]} <= {p["id"] for p in i["provenance"]} for i in body["ideas"])


def test_discover_accepts_emotion_name(client, graph):
    body = _discover(client, emotion="Relief").json()
    assert all(graph["Relief"] in {p["id"] for p in i["provenance"]} for i in body["ideas"])


def test_discover_bad_filter_is_400(client, graph):
    assert _discover(client, angle_id=graph["larry"]).status_code == 400


def test_discover_transfer_without_structure_is_400(client):
    assert _discover(client, mode="transfer").status_code == 400


def test_discover_transfer_makes_three(client, graph):
    res = _discover(client, mode="transfer", structure_id=graph["structure"])
    assert res.status_code == 200 and len(res.json()["ideas"]) == 3


def test_discover_n_is_bounded(client):
    assert _discover(client, n=50).status_code == 422


def test_discover_without_provider_is_503(client, monkeypatch):
    from reels_kg import config as root_config
    monkeypatch.setattr(config, "MOCK_PROVIDERS", False)
    monkeypatch.setattr(root_config, "GOOGLE_AI_STUDIO_KEY", "")
    res = _discover(client)
    assert res.status_code == 503 and "WMV_MOCK_PROVIDERS" in res.json()["detail"]


def test_discover_over_budget_is_429(client, monkeypatch):
    from reels_kg.wmv import ideas

    class Real:
        model_name = "real"

        def analyze_text(self, *a, **k):
            return "{}"
    monkeypatch.setattr(ideas, "make_client", lambda mock=None: Real())
    monkeypatch.setattr(config, "WMV_DAILY_USD_CAP", 0.0)
    assert _discover(client).status_code == 429


def test_list_ideas_by_status(client):
    _discover(client)
    assert len(client.get("/wmv/api/ideas?status=new", headers=BEARER).json()) == 3


def test_list_ideas_bad_status_is_400(client):
    assert client.get("/wmv/api/ideas?status=maybe", headers=BEARER).status_code == 400


def test_feedback_reject_updates_status(client):
    idea = _discover(client).json()["ideas"][0]
    res = client.post(f"/wmv/api/ideas/{idea['id']}/feedback", json={"action": "reject", "reason_tag": "not funny"},
                      headers=BEARER)
    assert res.status_code == 200 and res.json()["status"] == "rejected"


def test_feedback_save_moves_idea_to_saved(client):
    idea = _discover(client).json()["ideas"][0]
    client.post(f"/wmv/api/ideas/{idea['id']}/feedback", json={"action": "save"}, headers=BEARER)
    assert [i["id"] for i in client.get("/wmv/api/ideas?status=saved", headers=BEARER).json()] == [idea["id"]]


def test_feedback_bad_reason_is_400(client):
    idea = _discover(client).json()["ideas"][0]
    res = client.post(f"/wmv/api/ideas/{idea['id']}/feedback", json={"action": "reject", "reason_tag": "meh"},
                      headers=BEARER)
    assert res.status_code == 400


def test_feedback_unknown_idea_is_404(client):
    assert client.post("/wmv/api/ideas/99999/feedback", json={"action": "save"}, headers=BEARER).status_code == 404


def test_feedback_requires_auth(client):
    assert client.post("/wmv/api/ideas/1/feedback", json={"action": "save"}).status_code == 401


def test_feedback_changes_weights(client):
    idea = _discover(client).json()["ideas"][0]
    client.post(f"/wmv/api/ideas/{idea['id']}/feedback", json={"action": "reject", "reason_tag": "off-brand"},
                headers=BEARER)
    assert client.get("/wmv/api/weights", headers=BEARER).json()["n_neg"] == 2


def test_gapgrid_shape(client):
    grid = client.get("/wmv/api/gapgrid", headers=BEARER).json()
    assert len(grid["cells"]) == len(grid["angles"]) * len(grid["personas"])


def test_gapgrid_requires_auth(client):
    assert client.get("/wmv/api/gapgrid").status_code == 401


def test_weights_debug(client):
    body = client.get("/wmv/api/weights", headers=BEARER).json()
    assert body["n_pos"] == 1 and body["score_weights"]["novelty"] == 0.35


def test_options_list_filter_choices(client):
    body = client.get("/wmv/api/ideas/options", headers=BEARER).json()
    assert body["angle"] and body["persona"] and body["emotion"] and "too generic" in body["reason_tags"]


@pytest.mark.parametrize("page", ["/wmv/ideas", "/wmv/gaps"])
def test_pages_redirect_without_session(client, page):
    res = client.get(page, follow_redirects=False)
    assert res.status_code == 303 and res.headers["location"] == "/wmv/login"


def test_ideas_page_served_after_login(client):
    client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False)
    res = client.get("/wmv/ideas")
    assert res.status_code == 200 and "WMV Ideas" in res.text and res.headers["x-frame-options"] == "DENY"


def test_old_gaps_page_still_served_with_the_flag_off(client, monkeypatch):
    from reels_kg.wmv import ideas_routes
    monkeypatch.setattr(ideas_routes, "IDEAS_V2", False)
    client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False)
    res = client.get("/wmv/gaps")
    assert res.status_code == 200 and "WMV Gaps" in res.text


def test_ideas_page_has_the_new_sections_and_no_yellow(client):
    client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False)
    text = client.get("/wmv/ideas").text
    for marker in ("Make a new piece", "Edit this piece", "Save as new version", "Rewrite with notes", "Duplicate as a variant",
                   "api/ideas?", "api/carousel-studio/for-idea/", "api/scripts/generate", "api/ideas/from-reel", "api/gapgrid"):
        assert marker in text
    assert "#f4c430" not in text.lower() and "'/wmv/api" not in text and "window.confirm" not in text and "confirm(" not in text


def test_pages_use_relative_api_urls(client):
    client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False)
    text = client.get("/wmv/ideas").text + client.get("/wmv/gaps").text + client.get("/wmv/").text
    assert "'/wmv/api" not in text and "api/ideas/discover" in text


def test_mindmap_has_lens_and_generate_button(client):
    client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False)
    text = client.get("/wmv/").text
    assert 'id="lensToggle"' in text and "Generate ideas from here" in text
