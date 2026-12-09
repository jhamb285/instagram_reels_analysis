"""Ideas API v2: idea CRUD, hooks, from-reel, carousel scripts, script edits, studio on the DB, Library wall, redirects, graph."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import carousel_spec, carousel_studio as studio, carousel_writer, config, hook_scores, idea_jobs
from reels_kg.wmv import ideas_routes, ideas_store, jobs, library, store
from reels_kg.wmv.db import WMVDB
from reels_kg.wmv.mock_providers import mock_carousel_spec

from .content_helpers import FakeGemini, mock_providers  # noqa: F401

BEARER = {"Authorization": "Bearer test-token-123"}
API = "/wmv/api"
WORKER = f"{API}/carousel-worker"
STUDIO = f"{API}/carousel-studio"


@pytest.fixture
def libdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    lib = tmp_path / "library"
    lib.mkdir()
    monkeypatch.setattr(config, "WMV_LIBRARY_DIR", lib)
    monkeypatch.setattr(config, "WMV_MEDIA_DIR", tmp_path / "media")
    monkeypatch.setattr(library, "CAROUSEL_SCAN_TTL", 0.0)
    library.clear_carousel_cache()
    (lib / "carousel-designs.json").write_text(json.dumps({"designs": [
        {"slug": "type-led", "name": "Type-led", "group": "Site look", "motion": ["none", "cover", "all"]}]}))
    yield lib
    library.clear_carousel_cache()


@pytest.fixture
def client(wmv_config, mock_providers, libdir, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "WMV_WORKER", False)
    with TestClient(app, base_url="http://testserver") as c:
        yield c


def conn() -> WMVDB:
    db = WMVDB(config.WMV_DB_PATH)
    store.ensure_schema(db)
    return db


def drain() -> list[dict]:
    db = conn()
    try:
        return jobs.drain(db)
    finally:
        db.close()


def job(client: TestClient, job_id: int) -> dict:
    return client.get(f"{API}/jobs/{job_id}", headers=BEARER).json()


def new_idea(client: TestClient, **body) -> dict:
    res = client.post(f"{API}/ideas", json={"title": "Nobody picks the place", "pitch": "The chat that stalls.", **body}, headers=BEARER)
    assert res.status_code == 201, res.text
    return res.json()


def carousel_for(client: TestClient, idea_id: int, city: str = "dubai") -> int:
    res = client.post(f"{API}/scripts/generate", json={"idea_id": idea_id, "kind": "carousel", "city": city}, headers=BEARER)
    assert res.status_code == 202, res.text
    drain()
    return res.json()["script_id"]


def reel_for(client: TestClient, idea_id: int) -> int:
    res = client.post(f"{API}/scripts/generate", json={"idea_id": idea_id}, headers=BEARER)
    assert res.status_code == 202, res.text
    drain()
    return res.json()["script_id"]


# ── ideas: create, read, patch, delete ──

def test_manual_idea_create_get_patch(client):
    idea = new_idea(client, pillar="FOMO", hooks=["Who picks tonight?", {"line": "idk, you pick", "type": "behaviour"}])
    assert idea["code"].startswith("I-") and idea["origin"] == "manual" and idea["stage"] == "idea"
    assert [h["line"] for h in idea["hooks"]] == ["Who picks tonight?", "idk, you pick"]
    assert idea["hooks"][0]["score"]["scorer"] == "wmv-1" and idea["best_hook_score"] is not None
    assert idea["scripts"] == [] and idea["outputs"] == [] and idea["counts"] == {"scripts": 0, "outputs": 0}
    got = client.get(f"{API}/ideas/{idea['id']}", headers=BEARER).json()
    assert got["title"] == "Nobody picks the place" and got["pillar"] == "FOMO"
    patched = client.patch(f"{API}/ideas/{idea['id']}", json={"title": "Nobody picks", "notes": "n", "pillar": None}, headers=BEARER)
    assert patched.status_code == 200 and patched.json()["title"] == "Nobody picks" and patched.json()["pillar"] == ""


def test_idea_create_requires_title(client):
    assert client.post(f"{API}/ideas", json={"title": ""}, headers=BEARER).status_code == 422
    assert client.post(f"{API}/ideas", json={"title": "x", "content_type": "podcast"}, headers=BEARER).status_code == 422


def test_unknown_idea_is_404(client):
    assert client.get(f"{API}/ideas/99999", headers=BEARER).status_code == 404
    assert client.patch(f"{API}/ideas/99999", json={"notes": "x"}, headers=BEARER).status_code == 404
    assert client.delete(f"{API}/ideas/99999", headers=BEARER).status_code == 404


def test_ideas_need_auth(client):
    assert client.get(f"{API}/ideas/1").status_code == 401
    assert client.post(f"{API}/ideas", json={"title": "x"}).status_code == 401


def test_list_v2_filters_facets_and_counts(client):
    a = new_idea(client, title="Alpha", content_type="carousel", pillar="FOMO", city_scope="dubai")
    new_idea(client, title="Beta", content_type="reel", pillar="Identity")
    reel_for(client, a["id"])
    rows = client.get(f"{API}/ideas?view=v2", headers=BEARER).json()
    assert {r["title"] for r in rows} == {"Alpha", "Beta"}
    alpha = next(r for r in rows if r["title"] == "Alpha")
    assert alpha["counts"] == {"scripts": 1, "outputs": 0, "hooks": 0, "pieces": 0, "posted": 0} and alpha["stage"] == "scripted" and "best_hook_score" in alpha
    assert [r["title"] for r in client.get(f"{API}/ideas?pillar=FOMO", headers=BEARER).json()] == ["Alpha"]
    assert [r["title"] for r in client.get(f"{API}/ideas?q=beta", headers=BEARER).json()] == ["Beta"]
    assert [r["title"] for r in client.get(f"{API}/ideas?stage=scripted", headers=BEARER).json()] == ["Alpha"]
    assert {r["title"] for r in client.get(f"{API}/ideas?city=bangalore", headers=BEARER).json()} == {"Beta"}
    facets = client.get(f"{API}/ideas/facets", headers=BEARER).json()
    assert {"value": "FOMO", "count": 1} in facets["pillar"] and {"value": "scripted", "count": 1} in facets["stage"]
    assert {"value": "carousel", "count": 1} in facets["content_type"]


def test_ideas_list_without_new_params_keeps_the_discover_shape(client):
    new_idea(client)
    assert client.get(f"{API}/ideas", headers=BEARER).json() == []  # discover ideas only, as before
    assert client.get(f"{API}/ideas?status=nope", headers=BEARER).status_code == 400


def test_best_hook_score_comes_from_hook_scores(client):
    idea = new_idea(client, hooks=["Who picks tonight?"])
    db = conn()
    hook_scores.put(db, "Who picks tonight?", {"score": 7.5, "verdict": "good"})
    db.close()
    row = client.get(f"{API}/ideas?view=v2", headers=BEARER).json()[0]
    assert row["best_hook_score"] == 7.5
    assert client.get(f"{API}/ideas/{idea['id']}", headers=BEARER).json()["hooks"][0]["score"]["score"] == 7.5


def test_delete_is_soft_and_refuses_when_it_has_outputs(client):
    idea = new_idea(client)
    db = conn()
    ideas_store.add_output(db, idea["id"], "carousel", "i10-x", "dubai", "type-led")
    db.close()
    assert client.delete(f"{API}/ideas/{idea['id']}", headers=BEARER).status_code == 409
    res = client.delete(f"{API}/ideas/{idea['id']}?force=1", headers=BEARER)
    assert res.status_code == 200 and res.json()["status"] == "rejected"
    assert client.get(f"{API}/ideas?view=v2", headers=BEARER).json() == []
    other = new_idea(client, title="Other")
    assert client.delete(f"{API}/ideas/{other['id']}", headers=BEARER).json()["outputs"] == 0


# ── hooks ──

def test_hooks_crud_star_and_scores(client):
    idea = new_idea(client)
    iid = idea["id"]
    first = client.post(f"{API}/ideas/{iid}/hooks", json={"line": "Hook one?", "type": "question"}, headers=BEARER)
    assert first.status_code == 201 and first.json()["score"]["scorer"] == "wmv-1" and first.json()["id"] == "a"
    client.post(f"{API}/ideas/{iid}/hooks", json={"line": "Hook two."}, headers=BEARER)
    edited = client.patch(f"{API}/ideas/{iid}/hooks/a", json={"line": "Hook one, sharper?"}, headers=BEARER)
    assert edited.status_code == 200 and edited.json()["line"] == "Hook one, sharper?"
    starred = client.post(f"{API}/ideas/{iid}/hooks/b/star", headers=BEARER).json()["hooks"]
    assert [h.get("pick") for h in starred] == [None, True]
    deleted = client.delete(f"{API}/ideas/{iid}/hooks/a", headers=BEARER).json()
    assert deleted["ok"] and [h["id"] for h in deleted["hooks"]] == ["b"]
    assert client.patch(f"{API}/ideas/{iid}/hooks/zz", json={"line": "x"}, headers=BEARER).status_code == 404
    assert client.delete(f"{API}/ideas/{iid}/hooks/zz", headers=BEARER).status_code == 404


def test_hook_write_scores_with_the_scorer_when_it_exists(client, monkeypatch):
    monkeypatch.setattr(hook_scores, "score_line", lambda line: {"score": 6.0, "verdict": "ok"})
    idea = new_idea(client)
    hook = client.post(f"{API}/ideas/{idea['id']}/hooks", json={"line": "Scored line?"}, headers=BEARER).json()
    assert hook["score"]["score"] == 6.0


def test_suggest_hooks_job_appends_unstarred_hooks(client):
    idea = new_idea(client, hooks=["Mock hook number a, who decides?"])
    res = client.post(f"{API}/ideas/{idea['id']}/hooks/suggest", json={"n": 3}, headers=BEARER)
    assert res.status_code == 202
    drain()
    done = job(client, res.json()["job_id"])
    assert done["status"] == "done" and done["result"]["idea_id"] == idea["id"]
    assert len(done["result"]["added"]) == 2 and len(done["result"]["skipped"]) == 1  # one repeated the existing hook
    hooks = client.get(f"{API}/ideas/{idea['id']}", headers=BEARER).json()["hooks"]
    assert len(hooks) == 3 and not any(h.get("pick") for h in hooks)


def test_suggest_hooks_drops_lines_that_break_brand_rules(client, monkeypatch):
    fake = FakeGemini(text_responses=[{"hooks": [{"line": "Download the app now"}, {"line": "Who picks tonight?"}]}])
    monkeypatch.setattr(idea_jobs, "get_gemini", lambda: fake)
    idea = new_idea(client)
    res = client.post(f"{API}/ideas/{idea['id']}/hooks/suggest", json={}, headers=BEARER)
    drain()
    result = job(client, res.json()["job_id"])["result"]
    assert [h["line"] for h in result["added"]] == ["Who picks tonight?"] and result["skipped"] == ["Download the app now"]


# ── from a reel ──

def blueprinted_ref(client, url: str = "https://www.instagram.com/reel/IDEA1/") -> dict:
    res = client.post(f"{API}/ingest/reel", json={"url": url, "auto_script": False}, headers=BEARER)
    assert res.status_code == 202
    drain()
    ref = client.get(f"{API}/refs/{res.json()['ref_id']}", headers=BEARER).json()
    assert ref["status"] == "blueprinted"
    return ref


def test_from_reel_on_a_blueprinted_ref_makes_an_idea_linked_to_the_reel(client):
    ref = blueprinted_ref(client)
    res = client.post(f"{API}/ideas/from-reel", json={"ref_id": ref["id"], "content_type": "carousel"}, headers=BEARER)
    assert res.status_code == 202 and res.json()["job_kind"] == "idea_from_ref" and res.json()["cached"] is True
    drain()
    done = job(client, res.json()["job_id"])
    assert done["status"] == "done", done
    idea = client.get(f"{API}/ideas/{done['result']['idea_id']}", headers=BEARER).json()
    assert idea["origin"] == "reel" and idea["content_type"] == "carousel" and idea["ref_id"] == ref["id"]
    assert idea["source"]["reel_node"]["id"] == ref["meta"]["reel_node_id"]
    assert idea["source"]["blueprint"]["pattern"]
    assert len(idea["hooks"]) == 3 and idea["pillar"] == "Paradox of Choice"


def test_from_reel_with_a_new_url_chains_blueprint_then_idea(client):
    res = client.post(f"{API}/ideas/from-reel", json={"url": "https://www.instagram.com/reel/CHAIN1/"}, headers=BEARER)
    assert res.status_code == 202 and res.json()["job_kind"] == "blueprint" and res.json()["cached"] is False
    drain()
    blueprint = job(client, res.json()["job_id"])
    assert blueprint["status"] == "done" and blueprint["result"]["next_job_id"]
    idea_job = job(client, blueprint["result"]["next_job_id"])
    assert idea_job["status"] == "done" and idea_job["result"]["idea_id"]


def test_from_reel_by_reel_node_uses_its_blueprinted_ref(client):
    ref = blueprinted_ref(client, "https://www.instagram.com/reel/NODE1/")
    res = client.post(f"{API}/ideas/from-reel", json={"reel_node_id": ref["meta"]["reel_node_id"]}, headers=BEARER)
    assert res.status_code == 202 and res.json()["ref_id"] == ref["id"] and res.json()["job_kind"] == "idea_from_ref"


def test_from_reel_needs_exactly_one_source(client):
    assert client.post(f"{API}/ideas/from-reel", json={}, headers=BEARER).status_code == 400
    both = {"url": "https://www.instagram.com/reel/A1/", "ref_id": 1}
    assert client.post(f"{API}/ideas/from-reel", json=both, headers=BEARER).status_code == 400
    assert client.post(f"{API}/ideas/from-reel", json={"ref_id": 999}, headers=BEARER).status_code == 404
    assert client.post(f"{API}/ideas/from-reel", json={"reel_node_id": 999}, headers=BEARER).status_code == 404
    assert client.post(f"{API}/ideas/from-reel", json={"url": "https://youtube.com/watch?v=abc"}, headers=BEARER).status_code == 400


def test_idea_from_ref_drops_hooks_that_copy_the_source(client, monkeypatch):
    ref = blueprinted_ref(client, "https://www.instagram.com/reel/COPY1/")
    verbatim = ref["blueprint"]["hook"]["verbatim"]
    fake = FakeGemini(text_responses=[{"title": "Fresh idea", "pitch": "p", "hooks": [{"line": verbatim}, {"line": "Brand new line here?"}]}])
    monkeypatch.setattr(idea_jobs, "get_gemini", lambda: fake)
    res = client.post(f"{API}/ideas/from-reel", json={"ref_id": ref["id"], "match": False}, headers=BEARER)
    drain()
    result = job(client, res.json()["job_id"])["result"]
    assert result["dropped"] == [verbatim] and result["hooks"] == 1


# ── carousel scripts ──

def test_carousel_script_valid_on_first_try(client):
    idea = new_idea(client)
    script_id = carousel_for(client, idea["id"])
    script = client.get(f"{API}/scripts/{script_id}", headers=BEARER).json()
    assert script["kind"] == "carousel" and script["status"] == "in_review" and script["idea_id"] == idea["id"]
    assert script["draft"]["id"][0] == "i" and script["draft"]["city"] == "dubai" and len(script["versions"]) == 1
    assert script["guardrail_report"]["ok"] is True and script["latest_job"]["status"] == "done"
    assert carousel_spec.validate(script["draft"], "dubai") == []
    assert client.get(f"{API}/ideas/{idea['id']}", headers=BEARER).json()["stage"] == "scripted"


def test_carousel_script_valid_on_retry(client, monkeypatch):
    broken = mock_carousel_spec("i10-the-idk-cycle", "dubai")
    broken["hooks"] = broken["hooks"][:2]
    fake = FakeGemini(text_responses=[broken, mock_carousel_spec("i10-the-idk-cycle", "dubai")])
    monkeypatch.setattr(carousel_writer, "get_gemini", lambda: fake)
    idea = new_idea(client)
    script_id = carousel_for(client, idea["id"])
    script = client.get(f"{API}/scripts/{script_id}", headers=BEARER).json()
    assert script["guardrail_report"]["ok"] is True and len(fake.prompts) == 2
    assert "exactly 3 hooks" in fake.prompts[1] and script["latest_job"]["status"] == "done"
    result = job(client, script["latest_job"]["id"])["result"]
    assert result["attempts"] == 2 and result["passed"] is True


def test_carousel_script_keeps_the_last_attempt_and_reports_problems(client, monkeypatch):
    bad = mock_carousel_spec("i10-the-idk-cycle", "dubai")
    bad["hooks"] = bad["hooks"][:2]
    monkeypatch.setattr(carousel_writer, "get_gemini", lambda: FakeGemini(text_responses=[bad, bad]))
    idea = new_idea(client)
    script_id = carousel_for(client, idea["id"])
    script = client.get(f"{API}/scripts/{script_id}", headers=BEARER).json()
    assert script["status"] == "in_review" and script["guardrail_report"]["ok"] is False
    assert any("hooks" in p for p in script["guardrail_report"]["problems"])


def test_carousel_generate_needs_an_idea(client):
    res = client.post(f"{API}/scripts/generate", json={"brief": "x", "kind": "carousel"}, headers=BEARER)
    assert res.status_code == 400
    assert client.post(f"{API}/scripts/generate", json={"idea_id": 999999, "kind": "carousel"}, headers=BEARER).status_code == 404


def test_scripts_list_filters_by_kind_and_idea(client):
    idea = new_idea(client)
    carousel = carousel_for(client, idea["id"])
    reel = reel_for(client, idea["id"])
    assert [s["id"] for s in client.get(f"{API}/scripts", headers=BEARER).json()] == [reel]
    both = client.get(f"{API}/scripts?kind=all&idea_id={idea['id']}", headers=BEARER).json()
    assert {s["id"] for s in both} == {carousel, reel} and {s["kind"] for s in both} == {"reel", "carousel"}
    assert [s["id"] for s in client.get(f"{API}/scripts?kind=carousel", headers=BEARER).json()] == [carousel]
    assert client.get(f"{API}/scripts/{carousel}/idea", headers=BEARER).json() == {"idea_id": idea["id"]}
    assert client.get(f"{API}/scripts/9999/idea", headers=BEARER).status_code == 404


def test_idea_detail_lists_scripts_with_version_counts(client):
    idea = new_idea(client)
    script_id = carousel_for(client, idea["id"])
    scripts = client.get(f"{API}/ideas/{idea['id']}", headers=BEARER).json()["scripts"]
    assert scripts[0]["id"] == script_id and scripts[0]["kind"] == "carousel" and scripts[0]["versions"] == 1
    assert scripts[0]["city"] == "dubai" and scripts[0]["updated_at"] and scripts[0]["studio_id"].startswith("i")


def test_carousel_review_approve_and_regenerate(client):
    idea = new_idea(client)
    script_id = carousel_for(client, idea["id"])
    approved = client.post(f"{API}/scripts/{script_id}/review", json={"action": "approve"}, headers=BEARER)
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    assert client.get(f"{API}/exports", headers=BEARER).json() == {}
    regen = client.post(f"{API}/scripts/{script_id}/review", json={"action": "regenerate", "notes": "punchier"}, headers=BEARER)
    assert regen.status_code == 200 and regen.json()["status"] == "drafted"
    drain()
    script = client.get(f"{API}/scripts/{script_id}", headers=BEARER).json()
    assert len(script["versions"]) == 2 and script["status"] == "in_review"
    assert script["versions"][1]["draft"]["id"] == script["versions"][0]["draft"]["id"]


# ── editing scripts ──

def test_put_carousel_edit_adds_a_version_and_marks_outputs_stale(client):
    idea = new_idea(client)
    script_id = carousel_for(client, idea["id"])
    client.post(f"{API}/scripts/{script_id}/review", json={"action": "approve"}, headers=BEARER)
    draft = client.get(f"{API}/scripts/{script_id}", headers=BEARER).json()["draft"]
    db = conn()
    ideas_store.add_output(db, idea["id"], "carousel", draft["id"], "dubai", "type-led", "none", script_id)
    db.close()
    edited = copy.deepcopy(draft)
    edited["slides"][2]["headline"] = "Somebody finally suggests one"
    res = client.put(f"{API}/scripts/{script_id}", json={"draft": edited, "label": "sharper", "note": "tweak"}, headers=BEARER)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["version"] == 2 and body["status"] == "in_review" and body["stale_outputs"] == 1
    assert body["guardrail_report"]["ok"] is True and body["guardrail_report"]["note"] == "tweak"
    fresh = client.get(f"{API}/scripts/{script_id}", headers=BEARER).json()
    assert fresh["label"] == "sharper" and fresh["status"] == "in_review" and fresh["draft"]["slides"][2]["headline"].startswith("Somebody")
    outputs = client.get(f"{API}/ideas/{idea['id']}", headers=BEARER).json()["outputs"]
    assert outputs[0]["stale"] == 1


def test_put_carousel_edit_stores_the_report_without_blocking(client):
    idea = new_idea(client)
    script_id = carousel_for(client, idea["id"])
    draft = client.get(f"{API}/scripts/{script_id}", headers=BEARER).json()["draft"]
    draft["slides"][2]["headline"] = "AI picks 20 places"
    res = client.put(f"{API}/scripts/{script_id}", json={"draft": draft}, headers=BEARER)
    assert res.status_code == 200 and res.json()["guardrail_report"]["ok"] is False
    assert client.put(f"{API}/scripts/{script_id}", json={"draft": {"hooks": []}}, headers=BEARER).status_code == 422


def test_put_reel_edit_normalises_and_reruns_guardrails(client):
    idea = new_idea(client)
    script_id = reel_for(client, idea["id"])
    draft = client.get(f"{API}/scripts/{script_id}", headers=BEARER).json()["draft"]
    draft["lines"][0]["say"] = "Download the app"
    res = client.put(f"{API}/scripts/{script_id}", json={"draft": draft}, headers=BEARER)
    assert res.status_code == 200 and res.json()["version"] == 2 and res.json()["status"] == "in_review"
    assert res.json()["guardrail_report"]["edited"] is True and res.json()["draft"]["_passed"] is False
    assert res.json()["draft"]["style_id"] == draft["style_id"]
    assert client.put(f"{API}/scripts/{script_id}", json={"draft": {"lines": []}}, headers=BEARER).status_code == 422
    assert client.put(f"{API}/scripts/99999", json={"draft": draft}, headers=BEARER).status_code == 404


def test_duplicate_and_restore(client):
    idea = new_idea(client)
    script_id = carousel_for(client, idea["id"])
    original = client.get(f"{API}/scripts/{script_id}", headers=BEARER).json()
    dup = client.post(f"{API}/scripts/{script_id}/duplicate", json={"label": "Bangalore wording", "city": "bangalore"}, headers=BEARER)
    assert dup.status_code == 201
    copy_ = client.get(f"{API}/scripts/{dup.json()['script_id']}", headers=BEARER).json()
    assert copy_["idea_id"] == idea["id"] and copy_["label"] == "Bangalore wording" and copy_["city"] == "bangalore"
    assert copy_["draft"]["id"] != original["draft"]["id"] and copy_["draft"]["id"].startswith(original["draft"]["id"])
    assert copy_["draft"]["city"] == "bangalore" and len(copy_["versions"]) == 1
    edited = copy.deepcopy(original["draft"])
    edited["title"] = "Changed title"
    client.put(f"{API}/scripts/{script_id}", json={"draft": edited}, headers=BEARER)
    restored = client.post(f"{API}/scripts/{script_id}/restore", json={"version": 1}, headers=BEARER)
    assert restored.status_code == 200 and restored.json()["version"] == 3
    after = client.get(f"{API}/scripts/{script_id}", headers=BEARER).json()
    assert after["draft"]["title"] == original["draft"]["title"] and len(after["versions"]) == 3
    assert after["versions"][2]["guardrail_report"]["restored_from"] == 1
    assert client.post(f"{API}/scripts/{script_id}/restore", json={"version": 9}, headers=BEARER).status_code == 404
    assert client.post(f"{API}/scripts/{script_id}/duplicate", json={"label": "x", "city": "paris"}, headers=BEARER).status_code == 422


def test_send_to_build_approves_and_shows_in_exports(client):
    idea = new_idea(client)
    script_id = reel_for(client, idea["id"])
    res = client.post(f"{API}/scripts/{script_id}/send-to-build", json={"style_id": "voxA", "hook_pick": "b"}, headers=BEARER)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "approved" and body["hook_pick"] == "b" and body["style_id"] == "voxA"
    exports = client.get(f"{API}/exports", headers=BEARER).json()
    assert body["key"] in exports and body["key"].startswith(f"studio-{script_id}-")
    assert client.post(f"{API}/scripts/{script_id}/send-to-build", json={"style_id": "nope"}, headers=BEARER).status_code == 400
    carousel = carousel_for(client, idea["id"])
    assert client.post(f"{API}/scripts/{carousel}/send-to-build", headers=BEARER).status_code == 400


# ── studio on the database ──

def test_studio_lists_a_db_script_and_the_worker_gets_its_spec(client):
    idea = new_idea(client)
    script_id = carousel_for(client, idea["id"])
    cid = client.get(f"{API}/scripts/{script_id}", headers=BEARER).json()["draft"]["id"]
    listed = client.get(f"{STUDIO}/scripts?city=dubai", headers=BEARER).json()["scripts"]
    assert cid in {s["id"] for s in listed}
    assert client.get(f"{STUDIO}/scripts/{cid}", headers=BEARER).json()["cities"]["dubai"]["slide_count"] == 7
    assert client.get(f"{STUDIO}/matrix?city=dubai", headers=BEARER).json()["rows"][cid] == {}
    spec = client.get(f"{WORKER}/specs/{cid}/dubai", headers=BEARER)
    assert spec.status_code == 200 and spec.json()["slides"][2]["headline"] == "Nobody suggests a place"
    assert client.get(f"{WORKER}/specs/{cid}/bangalore", headers=BEARER).status_code == 404
    assert client.get(f"{WORKER}/specs/{cid}/dubai").status_code == 401


def test_worker_serves_the_edited_spec_not_the_old_file(client, libdir):
    idea = new_idea(client)
    script_id = carousel_for(client, idea["id"])
    draft = client.get(f"{API}/scripts/{script_id}", headers=BEARER).json()["draft"]
    old = copy.deepcopy(draft)
    old["title"] = "Old file title"
    (libdir / "carousel-specs").mkdir()
    (libdir / "carousel-specs" / f"{draft['id']}.dubai.json").write_text(json.dumps(old))
    draft["title"] = "Edited on the site"
    client.put(f"{API}/scripts/{script_id}", json={"draft": draft}, headers=BEARER)
    assert client.get(f"{WORKER}/specs/{draft['id']}/dubai", headers=BEARER).json()["title"] == "Edited on the site"


def test_worker_spec_falls_back_to_the_spec_file(client, libdir):
    (libdir / "carousel-specs").mkdir()
    spec = mock_carousel_spec("a77-from-file", "dubai")
    (libdir / "carousel-specs" / "a77-from-file.dubai.json").write_text(json.dumps(spec))
    assert client.get(f"{WORKER}/specs/a77-from-file/dubai", headers=BEARER).json()["title"] == spec["title"]


def test_put_spec_upserts_into_the_db_and_creates_the_idea(client):
    spec = mock_carousel_spec("a88-synced", "dubai")
    res = client.put(f"{WORKER}/specs/a88-synced/dubai", json=spec, headers=BEARER)
    assert res.status_code == 200 and res.json()["script"]["created"] is True
    again = client.put(f"{WORKER}/specs/a88-synced/dubai", json=spec, headers=BEARER).json()["script"]
    assert again["created"] is False and again["changed"] is False
    changed = {**spec, "title": "Changed locally"}
    assert client.put(f"{WORKER}/specs/a88-synced/dubai", json=changed, headers=BEARER).json()["script"]["changed"] is True
    other_city = {**mock_carousel_spec("a88-synced", "bangalore")}
    second = client.put(f"{WORKER}/specs/a88-synced/bangalore", json=other_city, headers=BEARER).json()["script"]
    assert second["idea_id"] == res.json()["script"]["idea_id"]
    idea = client.get(f"{API}/ideas/{second['idea_id']}", headers=BEARER).json()
    assert idea["content_type"] == "carousel" and {s["city"] for s in idea["scripts"]} == {"dubai", "bangalore"}
    assert idea["scripts"][0]["versions"] == 2


def test_complete_writes_idea_outputs_and_clears_stale(client):
    idea = new_idea(client)
    script_id = carousel_for(client, idea["id"])
    cid = client.get(f"{API}/scripts/{script_id}", headers=BEARER).json()["draft"]["id"]
    made = client.post(f"{STUDIO}/render-requests", json={"script_id": cid, "city": "dubai", "design": "type-led", "motion": "none"}, headers=BEARER)
    assert made.status_code == 202
    claimed = client.post(f"{WORKER}/claim", json={"worker": "t"}, headers=BEARER).json()["request"]
    assert claimed["script_id"] == cid
    assert client.post(f"{WORKER}/{claimed['id']}/complete", headers=BEARER).status_code == 200
    detail = client.get(f"{API}/ideas/{idea['id']}", headers=BEARER).json()
    out = detail["outputs"][0]
    assert (out["kind"], out["key"], out["city"], out["design"], out["script_id"]) == ("carousel", cid, "dubai", "type-led", script_id)
    assert out["label"] == f"{out['idea_number']}.1" and out["legacy_code"].startswith("C-") and detail["stage"] == "made" and out["stale"] == 0
    draft = client.get(f"{API}/scripts/{script_id}", headers=BEARER).json()["draft"]
    client.put(f"{API}/scripts/{script_id}", json={"draft": draft}, headers=BEARER)
    assert client.get(f"{API}/ideas/{idea['id']}", headers=BEARER).json()["outputs"][0]["stale"] == 1
    again = client.post(f"{STUDIO}/render-requests", json={"script_id": cid, "city": "dubai", "design": "type-led", "motion": "cover"}, headers=BEARER)
    claim2 = client.post(f"{WORKER}/claim", json={"worker": "t"}, headers=BEARER).json()["request"]
    client.post(f"{WORKER}/{claim2['id']}/complete", headers=BEARER)
    assert again.status_code == 202
    cleared = client.get(f"{API}/ideas/{idea['id']}", headers=BEARER).json()["outputs"]
    assert len(cleared) == 1 and cleared[0]["stale"] == 0 and cleared[0]["motion"] == "cover"


def test_fail_keeps_the_lint_text_on_the_request(client):
    idea = new_idea(client)
    cid = client.get(f"{API}/scripts/{carousel_for(client, idea['id'])}", headers=BEARER).json()["draft"]["id"]
    client.post(f"{STUDIO}/render-requests", json={"script_id": cid, "city": "dubai", "design": "type-led", "motion": "none"}, headers=BEARER)
    claimed = client.post(f"{WORKER}/claim", json={"worker": "t"}, headers=BEARER).json()["request"]
    text = "lint failed: $.slides[2].headline: 11 words; limit is 9"
    assert client.post(f"{WORKER}/{claimed['id']}/fail", json={"error": text}, headers=BEARER).status_code == 200
    got = client.get(f"{STUDIO}/render-requests/{claimed['id']}", headers=BEARER).json()
    assert got["status"] == "failed" and got["error"] == text
    assert ideas_store.list_outputs(conn()) == []


def test_for_idea_gives_the_create_content_panel(client):
    idea = new_idea(client)
    carousel_for(client, idea["id"])
    panel = client.get(f"{STUDIO}/for-idea/{idea['id']}", headers=BEARER).json()
    assert panel["idea_id"] == idea["id"] and len(panel["scripts"]["dubai"]) == 1 and panel["scripts"]["bangalore"] == []
    assert panel["scripts"]["dubai"][0]["studio_id"].startswith("i") and panel["designs"][0]["slug"] == "type-led"
    assert panel["rendered"] == [] and panel["requests"] == [] and "groups" in panel
    cid = panel["scripts"]["dubai"][0]["studio_id"]
    client.post(f"{STUDIO}/render-requests", json={"script_id": cid, "city": "dubai", "design": "type-led", "motion": "none"}, headers=BEARER)
    assert client.get(f"{STUDIO}/for-idea/{idea['id']}", headers=BEARER).json()["requests"][0]["status"] == "queued"
    assert client.get(f"{STUDIO}/for-idea/99999", headers=BEARER).status_code == 404


def test_ensure_idea_ids_repairs_a_script_without_a_studio_id(client):
    idea = new_idea(client)
    db = conn()
    sid = store.create_script(db, "idea", idea_id=idea["id"], city="dubai", kind="carousel")
    spec = mock_carousel_spec("zz", "dubai")
    del spec["id"], spec["series"]
    store.add_script_version(db, sid, spec, {}, None)
    db.close()
    panel = client.get(f"{STUDIO}/for-idea/{idea['id']}", headers=BEARER).json()
    assert panel["scripts"]["dubai"][0]["studio_id"][0] == "i"


# ── library ──

def test_wall_carries_numbers_idea_links_scores_and_overrides(client):
    idea = new_idea(client, pillar="FOMO", hooks=["x"])
    first = library.catalog()["items"][0]
    db = conn()
    ideas_store.add_output(db, idea["id"], "video", first["file"], "", first["style"])
    script_id = store.create_script(db, "idea", idea_id=idea["id"], city="dubai", kind="carousel")
    spec = mock_carousel_spec("i10-idk", "dubai")
    store.add_script_version(db, script_id, spec, {}, None)
    ideas_store.add_output(db, idea["id"], "carousel", "i10-idk", "dubai", "type-led", "none", script_id)
    ideas_store.mark_outputs_stale(db, script_id)
    hook_scores.put(db, first["line"], {"score": 8.0, "verdict": "strong"})
    hook_scores.put(db, spec["hooks"][0]["cover"], {"score": 5.5, "verdict": "ok"})
    db.close()
    wall = client.get(f"{API}/library/wall", headers=BEARER).json()
    video = wall["videos"][0]
    assert video["number"] == 1 and video["idea"]["id"] == idea["id"] and video["idea"]["code"] == idea["code"]
    assert video["idea"]["pillar"] == "FOMO" and video["hook_score"]["score"] == 8.0 and video["stale"] is False
    assert wall["videos"][1]["idea"] is None and wall["videos"][1]["number"] == 2
    assert video["title"] == next(c["name"] for c in wall["concepts"] if c["id"] == first["concept"])
    assert all(v["number"] for v in wall["videos"])
    patch = client.patch(f"{API}/library/items", json={"key": first["file"], "title": "My title", "caption": "My caption"}, headers=BEARER)
    assert patch.status_code == 200
    again = client.get(f"{API}/library/wall", headers=BEARER).json()["videos"][0]
    assert again["title"] == "My title" and again["caption"] == "My caption"
    client.patch(f"{API}/library/items", json={"key": first["file"], "title": ""}, headers=BEARER)
    assert client.get(f"{API}/library/wall", headers=BEARER).json()["videos"][0]["title"] != "My title"
    assert client.patch(f"{API}/library/items", json={"key": "nope.mp4", "title": "x"}, headers=BEARER).status_code == 404
    assert client.patch(f"{API}/library/items", json={"key": first["file"]}, headers=BEARER).status_code == 422


def test_wall_carousel_has_c_number_idea_stale_and_cover_scores(client, libdir):
    from .test_p5_library_carousels import write_carousel

    idea = new_idea(client)
    write_carousel(libdir / "carousels", "i10-idk", "dubai", "I", ["type-led"])
    db = conn()
    script_id = store.create_script(db, "idea", idea_id=idea["id"], city="dubai", kind="carousel")
    store.add_script_version(db, script_id, mock_carousel_spec("i10-idk", "dubai"), {}, None)
    ideas_store.add_output(db, idea["id"], "carousel", "i10-idk", "dubai", "type-led", "none", script_id)
    ideas_store.mark_outputs_stale(db, script_id)
    hook_scores.put(db, "Guess dubai's busiest night.", {"score": 4.0, "verdict": "meh"})
    db.close()
    carousel = next(c for c in client.get(f"{API}/library/wall", headers=BEARER).json()["carousels"] if c["id"] == "i10-idk")
    assert carousel["number"] == 1 and carousel["number_label"] == "C-01" and carousel["stale"] is True
    assert carousel["idea"]["id"] == idea["id"] and carousel["title"] == carousel["title_default"]
    assert carousel["cities"]["dubai"]["hooks"][0]["score"]["score"] == 4.0
    client.patch(f"{API}/library/items", json={"key": "i10-idk", "caption": "Edited caption"}, headers=BEARER)
    assert next(c for c in client.get(f"{API}/library/wall", headers=BEARER).json()["carousels"] if c["id"] == "i10-idk")["caption"] == "Edited caption"


# ── old URLs ──

@pytest.fixture
def logged_in(client):
    assert client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False).status_code == 303
    return client


def test_old_pages_still_render_with_the_flag_off(logged_in, monkeypatch):
    monkeypatch.setattr(ideas_routes, "IDEAS_V2", False)
    for path in ("/wmv/gaps", "/wmv/copy", "/wmv/scripts"):
        assert logged_in.get(path, follow_redirects=False).status_code == 200


def test_old_urls_redirect_when_the_flag_is_on(logged_in, monkeypatch):
    monkeypatch.setattr(ideas_routes, "IDEAS_V2", True)
    expected = {"/wmv/gaps": "/wmv/ideas?view=gaps", "/wmv/copy": "/wmv/ideas?new=reel",
                "/wmv/copy?ref=12": "/wmv/ideas?new=reel&ref=12", "/wmv/scripts": "/wmv/ideas?stage=scripted"}
    for path, target in expected.items():
        res = logged_in.get(path, follow_redirects=False)
        assert res.status_code == 307 and res.headers["location"] == target
    assert logged_in.get("/wmv/copy?ref=x", follow_redirects=False).status_code == 422


def test_redirects_ask_for_login_first(client, monkeypatch):
    monkeypatch.setattr(ideas_routes, "IDEAS_V2", True)
    res = client.get("/wmv/gaps", follow_redirects=False)
    assert res.status_code == 303 and res.headers["location"] == "/wmv/login"


def test_ideas_v2_flag_is_on_so_old_urls_redirect(logged_in):
    assert ideas_routes.IDEAS_V2 is True
    assert logged_in.get("/wmv/gaps", follow_redirects=False).status_code == 307


# ── graph ──

def test_graph_idea_nodes_carry_stage_and_code(client):
    idea = new_idea(client)
    graph = client.get(f"{API}/graph?types=idea", headers=BEARER).json()
    node = next(n for n in graph["nodes"] if n["id"] == idea["id"])
    assert node["stage"] == "idea" and node["code"] == idea["code"]


def test_node_payload_has_outputs_and_page_links(client):
    ref = blueprinted_ref(client, "https://www.instagram.com/reel/GRAPH1/")
    res = client.post(f"{API}/ideas/from-reel", json={"ref_id": ref["id"]}, headers=BEARER)
    drain()
    idea_id = job(client, res.json()["job_id"])["result"]["idea_id"]
    db = conn()
    ideas_store.add_output(db, idea_id, "carousel", "i10-idk", "dubai", "type-led")
    db.close()
    node = client.get(f"{API}/nodes/{idea_id}", headers=BEARER).json()
    code = ideas_store.code_for(client.get(f"{API}/ideas/{idea_id}", headers=BEARER).json()["number"])
    assert node["node"]["stage"] == "made" and node["node"]["code"] == code
    assert node["outputs"][0]["legacy_code"].startswith("C-") and node["outputs"][0]["code"].endswith(".1") and node["outputs"][0]["key"] == "i10-idk"
    links = node["page_links"]
    assert links["ideas"] == f"ideas#{code}" and links["reel"] == f"reels#{ref['meta']['reel_node_id']}"
    assert links["library"] == f"library#{node['outputs'][0]['code']}"
    reel = client.get(f"{API}/nodes/{ref['meta']['reel_node_id']}", headers=BEARER).json()
    assert reel["page_links"]["ideas"] == f"ideas#{code}" and reel["outputs"][0]["idea_id"] == idea_id


# ── validator and ids ──

def test_validator_flags_the_usual_mistakes():
    spec = mock_carousel_spec("i10-x", "dubai")
    assert carousel_spec.validate(spec, "dubai") == []
    assert carousel_spec.validate(spec, "bangalore")
    bad = copy.deepcopy(spec)
    bad["slides"] = bad["slides"][:3]
    bad["hooks"][1]["type"] = "question"
    bad["slides"][1]["body"] = "Join 12000 people on TikTok 🎉"
    problems = " | ".join(carousel_spec.validate(bad, "dubai"))
    for fragment in ("3 slides", "hook types must all differ", "typed number", "TikTok", "emojis", "second-to-last"):
        assert fragment in problems


def test_studio_ids_fit_the_kit_and_skip_taken_numbers(client):
    db = conn()
    from reels_kg.wmv import carousel_sync

    first = carousel_sync.new_studio_id(db, "A title: with, punctuation!", 4)
    assert first == "i10-a-title-with-punctuation"  # i04 belongs to the series map, so the first free number is used
    assert carousel_spec.ID_RE.match(first) and carousel_sync.STUDIO_ID_RE.match(first)
    assert carousel_sync.new_studio_id(db, "x", 500).startswith("i10-")
    assert carousel_sync.variant_id(db, "a01-busiest-night", "Bangalore wording") == "a01-busiest-night-bangalore-wording"
    db.close()


def test_idea_from_a_video_keeps_its_format_by_default(client, monkeypatch):
    ref = blueprinted_ref(client, "https://www.instagram.com/reel/KEEP1/")
    fake = FakeGemini(text_responses=[{"title": "Same video, our city", "pitch": "p",
                                       "hooks": [{"line": ref["blueprint"]["hook"]["verbatim"], "sub": "Me in Dubai:"}]}])
    monkeypatch.setattr(idea_jobs, "get_gemini", lambda: fake)
    res = client.post(f"{API}/ideas/from-reel", json={"ref_id": ref["id"]}, headers=BEARER)
    drain()
    result = job(client, res.json()["job_id"])["result"]
    assert result["match"] is True and result["hooks"] == 1 and result["dropped"] == []
    idea = client.get(f"{API}/ideas/{result['idea_id']}", headers=BEARER).json()
    assert idea["extra"]["match_reference"] is True and idea["content_type"] == "reel"


def test_matched_script_is_judged_on_the_reference_shape():
    from reels_kg.wmv import brand, guardrails

    hook = {"say": "So, how is your weekend in Dubai?", "on_screen": "So, how is your weekend in Dubai?"}
    content = {"match_reference": True, "hooks": {"a": hook, "b": hook, "c": hook},
               "lines": [{"say": "", "on_screen": "Me in Dubai:", "visual": "game scene"}] * 3
               + [{"say": f"You just pick. {brand.END_CARD_LINE}", "on_screen": "You just pick.", "visual": "end card"}],
               "end_card": {"payoff": "You just pick.", "line": brand.END_CARD_LINE, "url": brand.SITE}}
    assert guardrails.check_wmv_rules(content)["passed"]
    assert not guardrails.check_wmv_rules({**content, "match_reference": False})["passed"]
