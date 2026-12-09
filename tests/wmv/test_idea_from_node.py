"""Ideas from analysed posts and reels (no video download): job idea_from_node, from-reel routing, 409, fallback, Reels flags."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import blueprint, config, idea_jobs, jobs, reels, store
from reels_kg.wmv.db import WMVDB

from .content_helpers import FakeGemini, mock_providers  # noqa: F401

BEARER = {"Authorization": "Bearer test-token-123"}
API = "/wmv/api"
POST_URL = "https://www.instagram.com/p/POST111/"
REEL_URL = "https://www.instagram.com/reel/VID111/"
MESSAGE = ("This post hasn't been analysed yet. Send the link to Kronus on Telegram first; it appears in Reels "
           "within a minute, then try again.")


@pytest.fixture
def client(wmv_config, mock_providers, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "WMV_WORKER", False)
    with TestClient(app, base_url="http://testserver") as c:
        yield c


def conn() -> WMVDB:
    db = WMVDB(config.WMV_DB_PATH)
    store.ensure_schema(db)
    return db


def add_node(code: str, url: str, post_type: str, analysed: bool = True) -> int:
    meta = {"url": url, "shortcode": code, "post_type": post_type, "from_brain": True, "image_count": 5 if post_type != "reel" else 0}
    if analysed:
        meta.update(hook_text="Your saved posts are a graveyard", summary="Saved posts nobody reopens", hook_type="bold_claim",
                    target_audience="planners", niche="events", pillar="Paradox of Choice",
                    analysis=[{"name": "audit", "text": "Hook lands in the first slide."}], entities=[{"name": "saved posts"}])
    db = conn()
    try:
        return db.upsert_node("reel", f"{code} ({code})", body="", status="active", meta=meta)
    finally:
        db.close()


def drain() -> None:
    db = conn()
    try:
        jobs.drain(db)
    finally:
        db.close()


def from_reel(client: TestClient, **body):
    return client.post(f"{API}/ideas/from-reel", json=body, headers=BEARER)


def job(client: TestClient, job_id: int) -> dict:
    return client.get(f"{API}/jobs/{job_id}", headers=BEARER).json()


def test_post_node_makes_an_idea_linked_to_the_node_with_origin_reel(client):
    node = add_node("POST111", POST_URL, "carousel")

    res = from_reel(client, reel_node_id=node, content_type="carousel")
    drain()

    done = job(client, res.json()["job_id"])
    idea = client.get(f"{API}/ideas/{done['result']['idea_id']}", headers=BEARER).json()
    assert (res.status_code, res.json()["job_kind"], done["kind"], done["status"]) == (202, "idea_from_node", "idea_from_node", "done")
    assert (idea["origin"], idea["source"]["reel_node"]["id"], len(idea["hooks"])) == ("reel", node, 3)


def test_post_url_is_resolved_by_shortcode_to_the_analysed_node(client):
    node = add_node("POST111", POST_URL, "carousel")

    res = from_reel(client, url="https://instagram.com/p/POST111/?utm_source=ig_web_copy_link")
    drain()

    result = job(client, res.json()["job_id"])["result"]
    assert (res.json()["job_kind"], result["reel_node_id"]) == ("idea_from_node", node)


def test_unanalysed_post_url_is_a_409_with_a_plain_message(client):
    add_node("POST111", POST_URL, "carousel", analysed=False)

    res = from_reel(client, url=POST_URL)

    assert (res.status_code, res.json()["detail"]) == (409, MESSAGE)


def test_unknown_post_url_is_a_409_too(client):
    assert from_reel(client, url="https://www.instagram.com/p/NOPE999/").status_code == 409


def test_video_reel_node_with_a_supported_link_keeps_the_blueprint_path(client):
    node = add_node("VID111", REEL_URL, "reel")

    res = from_reel(client, reel_node_id=node)

    assert (res.status_code, res.json()["job_kind"]) == (202, "blueprint")


def test_blueprint_failure_falls_back_to_the_stored_analysis(client, monkeypatch):
    node = add_node("VID111", REEL_URL, "reel")
    monkeypatch.setattr(blueprint, "run_blueprint", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("download blocked")))

    res = from_reel(client, reel_node_id=node)
    drain()

    first = job(client, res.json()["job_id"])
    second = job(client, first["result"]["next_job_id"])
    assert (first["status"], first["result"]["fallback"], second["kind"], second["status"]) == (
        "done", "stored analysis", "idea_from_node", "done")
    assert second["result"]["idea_id"]


def test_blueprint_failure_without_a_stored_analysis_still_fails(client, monkeypatch):
    monkeypatch.setattr(blueprint, "run_blueprint", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("download blocked")))

    res = from_reel(client, url="https://www.instagram.com/reel/NOPE111/")
    drain()

    assert job(client, res.json()["job_id"])["status"] == "failed"


def test_prompt_uses_the_stored_analysis_and_never_the_creator(client):
    db = conn()
    node = add_node("POST111", POST_URL, "carousel")
    fake = FakeGemini(text_responses=[{"title": "Graveyard", "pitch": "p", "hooks": [{"line": "Your saved posts are a graveyard"},
                                                                                  {"line": "Reopened any saved post lately?"}]}])

    result = idea_jobs.run_idea_from_node(db, {"reel_node_id": node, "content_type": "carousel", "city": "dubai", "match": False},
                                          gemini=fake)

    assert ("Saved posts nobody reopens" in fake.prompts[0], "Hook lands in the first slide" in fake.prompts[0],
            result["dropped"], result["hooks"]) == (True, True, ["Your saved posts are a graveyard"], 1)
    db.close()


def test_node_without_analysis_is_refused_by_the_job(client):
    db = conn()
    node = add_node("POST111", POST_URL, "carousel", analysed=False)

    with pytest.raises(idea_jobs.IdeaGenError):
        idea_jobs.run_idea_from_node(db, {"reel_node_id": node}, gemini=FakeGemini())
    db.close()


def test_reels_payload_carries_can_make_idea(client):
    add_node("POST111", POST_URL, "carousel")
    add_node("RAW222", "https://www.instagram.com/p/RAW222/", "carousel", analysed=False)
    db = conn()
    reels.ensure_schema(db)
    reels.add_pending(db, "https://www.instagram.com/p/NEWPOST1/", note="x")
    reels.add_pending(db, "https://www.instagram.com/reel/NEWREEL1/", note="x")
    db.close()

    data = client.get(f"{API}/reels", headers=BEARER).json()

    cards = {c["shortcode"]: c for c in data["reels"]}
    pending = {p["url"]: p for p in data["pending"]}
    assert (cards["POST111"]["copy"]["supported"], cards["POST111"]["can_make_idea"], cards["RAW222"]["can_make_idea"],
            pending["https://www.instagram.com/p/NEWPOST1/"]["can_make_idea"],
            pending["https://www.instagram.com/reel/NEWREEL1/"]["can_make_idea"]) == (False, True, False, False, True)
    assert client.get(f"{API}/reels/{cards['POST111']['id']}", headers=BEARER).json()["can_make_idea"] is True


def test_reels_page_offers_the_make_button_for_posts_and_a_note_for_unanalysed_links(client):
    client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False)

    html = client.get("/wmv/reels").text

    assert ("r.can_make_idea" in html, "Not analysed yet" in html, "ideas?new=reel&" in html) == (True, True, True)


def test_ideas_page_follows_jobs_with_next_job_id_and_names_the_node_job(client):
    client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False)

    html = client.get("/wmv/ideas").text

    assert ("idea_from_node" in html, "job.result.next_job_id && !job.result.idea_id" in html) == (True, True)


# ── keep the format (match) and the source's city ──

def add_guide_post() -> int:
    node = add_node("GUIDE1", "https://www.instagram.com/p/GUIDE1/", "carousel")
    db = conn()
    try:
        row = db.get_node(node)
        meta = idea_jobs.node_meta(row)
        meta.update(topic="Bangalore weekend gig guide", entities=[{"name": "bangalore"}],
                    analysis=[{"name": "carousel_structure", "text": "Slide 2 (Friday): a table of events. " + "x" * 3000 + " END-OF-STRUCTURE"}])
        db.upsert_node("reel", row["title"], body="", status="active", meta=meta)
    finally:
        db.close()
    return node


def test_a_post_keeps_its_format_and_city_by_default(client):
    node = add_guide_post()
    res = from_reel(client, reel_node_id=node)
    assert res.status_code == 202
    drain()
    result = job(client, res.json()["job_id"])["result"]
    assert result["match"] is True and result["city"] == "bangalore"
    idea = client.get(f"{API}/ideas/{result['idea_id']}", headers=BEARER).json()
    assert idea["extra"]["match_reference"] is True and idea["content_type"] == "carousel"


def test_match_prompt_keeps_the_whole_structure_and_forbids_a_new_format():
    node = add_guide_post()
    db = conn()
    try:
        prompt, _banned = idea_jobs.build_node_prompt(db, db.get_node(node), "carousel", "bangalore", match=True)
        plain, _ = idea_jobs.build_node_prompt(db, db.get_node(node), "carousel", "bangalore")
    finally:
        db.close()
    assert "THE SAME FORMAT" in prompt and "END-OF-STRUCTURE" in prompt
    assert "END-OF-STRUCTURE" not in plain and "pattern only" in plain


def test_an_explicit_choice_overrides_the_defaults(client):
    node = add_guide_post()
    res = from_reel(client, reel_node_id=node, match=False, city="dubai")
    drain()
    result = job(client, res.json()["job_id"])["result"]
    assert result["match"] is False and result["city"] == "dubai"


def test_source_city_needs_exactly_one_of_our_cities():
    assert idea_jobs.source_city({"topic": "Bengaluru gigs"}) == "bangalore"
    assert idea_jobs.source_city({"topic": "Dubai vs Bangalore nightlife"}) is None
    assert idea_jobs.source_city({"topic": "Weekend plans"}) is None
