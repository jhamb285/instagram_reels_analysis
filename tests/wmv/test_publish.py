"""Publishing: posting library items to Instagram and managing ad budgets, against a fake Meta API.

Covers the login rule (posting and budgets need a real login even on an open site), the reel and carousel
upload sequences, the signed slide URLs Meta fetches, the boost that falls back to "needs_ad" when Meta
refuses the ad, the budget limits and the ownership check before any campaign is touched.
"""
from __future__ import annotations

import json
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import config, library, publish
from reels_kg.wmv.db import WMVDB

from .test_p5_library_carousels import CID, STYLES, write_carousel

BEARER = {"Authorization": "Bearer test-token-123"}
TOKEN = "page-token-secret"
IG_USER = "17840000000000001"
ACCOUNT = "233340346"
VIDEO = "WMV_Demo_reel.mp4"
MEDIA_ID = "18090000000000001"
PERMALINK = "https://www.instagram.com/reel/TEST/"
DEV_MODE_ERROR = "Ads creative post was created by an app that is in development mode."


class FakeMeta:
    """Answers the Graph API calls publish.py makes and records every request."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.refuse_ad = True
        self.campaign_ads: list[dict] = []
        self.owner = ACCOUNT
        self.fail_publish = ""
        self.upload_reply: httpx.Response | None = None
        self.container_status = "FINISHED"
        self._next = 100

    def _id(self) -> str:
        self._next += 1
        return str(10_000_000 + self._next)

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/", 2)[-1] if request.url.host == "graph.facebook.com" else request.url.path
        if request.method == "GET":
            params = dict(request.url.params)
        else:
            params = dict(urllib.parse.parse_qsl(request.content.decode(errors="replace")))
        self.calls.append((request.method, path, params))
        return self.answer(request, path, params)

    def answer(self, request: httpx.Request, path: str, params: dict) -> httpx.Response:  # noqa: C901, PLR0911
        ok = lambda body: httpx.Response(200, json=body)  # noqa: E731
        if request.url.host == "rupload.facebook.com":
            return self.upload_reply or ok({"success": True})
        if request.method == "POST" and path == f"{IG_USER}/media":
            body = {"id": self._id()}
            if params.get("upload_type") == "resumable":
                body["uri"] = "https://rupload.facebook.com/ig-api-upload/" + body["id"]
            return ok(body)
        if request.method == "POST" and path == f"{IG_USER}/media_publish":
            if self.fail_publish:
                return httpx.Response(400, json={"error": {"message": self.fail_publish}})
            return ok({"id": MEDIA_ID})
        if request.method == "GET" and path == MEDIA_ID:
            return ok({"permalink": PERMALINK})
        if request.method == "POST" and path == f"act_{ACCOUNT}/campaigns":
            return ok({"id": "52500000000000001"})
        if request.method == "POST" and path == f"act_{ACCOUNT}/adsets":
            return ok({"id": "52500000000000002"})
        if request.method == "POST" and path == f"act_{ACCOUNT}/adcreatives":
            if self.refuse_ad:
                return httpx.Response(400, json={"error": {"message": DEV_MODE_ERROR, "error_subcode": 1885183}})
            return ok({"id": "52500000000000003"})
        if request.method == "POST" and path == f"act_{ACCOUNT}/ads":
            return ok({"id": "52500000000000004"})
        if request.method == "GET" and path == f"act_{ACCOUNT}/campaigns":
            return ok({"data": [{
                "id": "52500000000000001", "name": "WMV | Demo | Dubai", "status": "PAUSED", "effective_status": "PAUSED",
                "adsets": {"data": [{"id": "52500000000000002", "name": "Dubai", "status": "PAUSED",
                                     "effective_status": "PAUSED", "daily_budget": "15000",
                                     "end_time": "2026-12-01T00:00:00+0000", "ads": {"data": self.campaign_ads}}]},
                "insights": {"data": [{"spend": "42.5", "impressions": "900", "reach": "700", "inline_link_clicks": "12"}]},
            }]})
        if request.method == "GET" and params.get("fields") == "account_id":
            return ok({"account_id": self.owner, "id": path})
        if request.method == "GET" and params.get("fields") == "start_time,end_time":
            return ok({"start_time": "2026-11-28T15:09:22+0530", "end_time": "2026-12-01T15:09:22+0530", "id": path})
        if request.method == "GET" and "adsets" in params.get("fields", ""):
            return ok({"adsets": {"data": [{"id": "52500000000000002", "ads": {"data": self.campaign_ads}}]}})
        if request.method == "GET":
            return ok({"status_code": self.container_status, "status": "Error: the video could not be read"})
        return ok({"success": True})


@pytest.fixture
def meta(monkeypatch: pytest.MonkeyPatch, wmv_config, tmp_path: Path) -> FakeMeta:  # noqa: ANN001
    fake = FakeMeta()
    lib = tmp_path / "library"
    lib.mkdir()
    (lib / VIDEO).write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"v" * 4000)
    write_carousel(lib / "carousels", CID, "dubai", "A", STYLES)
    monkeypatch.setattr(config, "WMV_LIBRARY_DIR", lib)
    monkeypatch.setattr(config, "WMV_MASTERS_DIR", tmp_path / "masters")
    monkeypatch.setattr(library, "CAROUSEL_SCAN_TTL", 0.0)
    library.clear_carousel_cache()
    monkeypatch.setattr(config, "IG_ACCESS_TOKEN", TOKEN)
    monkeypatch.setattr(config, "IG_USER_ID", IG_USER)
    monkeypatch.setattr(config, "FB_PAGE_ID", "1463178400212846")
    monkeypatch.setattr(config, "FB_AD_ACCOUNT_ID", ACCOUNT)
    monkeypatch.setattr(config, "WMV_PUBLIC_BASE_URL", "http://example.test/wmv")
    monkeypatch.setattr(config, "WMV_AUTH_DISABLED", True)  # the live site is open; publishing must not be
    monkeypatch.setattr(config, "WMV_PUBLISH_OPEN", False)
    monkeypatch.setattr(publish, "_transport", httpx.MockTransport(fake.handler))
    monkeypatch.setattr(publish, "POLL_SECONDS", 0.0)
    monkeypatch.setattr(publish, "_spawn", publish._run_post)  # post inline so the test sees the result
    yield fake
    library.clear_carousel_cache()


@pytest.fixture
def client(meta: FakeMeta) -> TestClient:  # noqa: ARG001
    return TestClient(app)


@pytest.fixture
def db(meta: FakeMeta) -> WMVDB:  # noqa: ARG001
    database = WMVDB(config.WMV_DB_PATH)
    yield database
    database.close()


def video_post(**extra: object) -> dict:
    return {"kind": "video", "key": VIDEO, "caption": "It's late.\n\n#dubainightlife", "title": "Demo", **extra}


# ── Who may post ──

def test_should_show_the_state_but_keep_it_locked_when_the_site_is_open(client: TestClient) -> None:
    state = client.get("/wmv/api/publish/state").json()
    assert state["configured"] is True
    assert state["unlocked"] is False
    assert {a["key"] for a in state["audiences"]} >= {"dubai_afterwork", "bangalore_youngpros", "dubai_comedy"}


@pytest.mark.parametrize(("method", "path", "body"), [
    ("post", "/wmv/api/publish/posts", video_post()),
    ("get", "/wmv/api/publish/campaigns", None),
    ("post", "/wmv/api/publish/boosts", {"ig_media_id": MEDIA_ID, "audience": "dubai_afterwork", "daily_inr": 100, "days": 3}),
    ("post", "/wmv/api/publish/campaigns/52500000000000001/status", {"active": True}),
    ("patch", "/wmv/api/publish/adsets/52500000000000002", {"daily_inr": 200}),
])
def test_should_refuse_posting_and_budget_calls_without_a_login(client: TestClient, meta: FakeMeta, method: str,
                                                                  path: str, body: dict | None) -> None:
    response = client.request(method, path, json=body)
    assert response.status_code == 401
    assert meta.calls == []


def test_should_unlock_with_the_password_and_reject_a_wrong_one(client: TestClient) -> None:
    assert client.post("/wmv/api/publish/login", json={"password": "nope"}).status_code == 401
    assert client.post("/wmv/api/publish/login", json={"password": "correct horse"}).json() == {"unlocked": True}
    assert client.get("/wmv/api/publish/state").json()["unlocked"] is True


def test_should_allow_everything_when_publishing_is_explicitly_open(client: TestClient,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "WMV_PUBLISH_OPEN", True)
    assert client.post("/wmv/api/publish/posts", json=video_post()).status_code == 200


# ── Posting ──

def test_should_upload_and_publish_a_reel_from_the_server_file(client: TestClient, meta: FakeMeta) -> None:
    post = client.post("/wmv/api/publish/posts", json=video_post(), headers=BEARER).json()
    done = client.get(f"/wmv/api/publish/posts/{post['id']}", headers=BEARER).json()
    assert (done["status"], done["ig_media_id"], done["permalink"], done["quality"]) == ("published", MEDIA_ID, PERMALINK, "library copy")
    container = next(p for m, path, p in meta.calls if m == "POST" and path == f"{IG_USER}/media")
    assert container["media_type"] == "REELS"
    assert container["upload_type"] == "resumable"
    assert container["caption"] == "It's late.\n\n#dubainightlife"
    state = client.get("/wmv/api/publish/state").json()
    assert state["posts"][f"video:{VIDEO}"]["permalink"] == PERMALINK


def test_should_prefer_the_full_quality_master_when_the_server_has_it(meta: FakeMeta) -> None:  # noqa: ARG001
    config.WMV_MASTERS_DIR.mkdir()
    (config.WMV_MASTERS_DIR / VIDEO).write_bytes(b"master")
    path, quality = publish.resolve_video(VIDEO)
    assert (path.parent, quality) == (config.WMV_MASTERS_DIR, "master")


def test_should_post_a_carousel_with_the_chosen_cover_first(client: TestClient, meta: FakeMeta) -> None:
    body = {"kind": "carousel", "key": CID, "city": "dubai", "style": STYLES[0], "hook": "b", "caption": "Guess."}
    post = client.post("/wmv/api/publish/posts", json=body, headers=BEARER).json()
    assert client.get(f"/wmv/api/publish/posts/{post['id']}", headers=BEARER).json()["status"] == "published"
    containers = [p for m, path, p in meta.calls if m == "POST" and path == f"{IG_USER}/media"]
    slides, parent = containers[:-1], containers[-1]
    assert [s["image_url"].rsplit("/", 1)[-1] for s in slides] == ["cover-b.jpg", "02.jpg", "03.jpg", "04.jpg"]
    assert all(s["is_carousel_item"] == "true" for s in slides)
    assert parent["media_type"] == "CAROUSEL"
    assert len(parent["children"].split(",")) == 4


def test_should_serve_a_signed_slide_without_login_and_refuse_a_forged_or_expired_one(client: TestClient,
                                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "WMV_AUTH_DISABLED", False)
    url = publish.public_slide_url(CID, "dubai", STYLES[0], "02.jpg")
    path = url.removeprefix("http://example.test")
    assert client.get(path).status_code == 200
    expires, signature = path.split("/")[4:6]
    assert client.get(path.replace(signature, "0" * 40)).status_code == 404
    assert client.get(path.replace("02.jpg", "03.jpg")).status_code == 404
    monkeypatch.setattr(publish, "_now", lambda: float(expires) + 1)
    assert client.get(path).status_code == 404


def test_should_not_post_the_same_item_twice_unless_asked(client: TestClient) -> None:
    assert client.post("/wmv/api/publish/posts", json=video_post(), headers=BEARER).status_code == 200
    again = client.post("/wmv/api/publish/posts", json=video_post(), headers=BEARER)
    assert again.status_code == 400
    assert "already on Instagram" in again.json()["detail"]
    assert client.post("/wmv/api/publish/posts", json=video_post(again=True), headers=BEARER).status_code == 200


def test_should_record_the_failure_and_hide_the_token_when_meta_refuses(client: TestClient, meta: FakeMeta) -> None:
    meta.fail_publish = f"Bad request for token {TOKEN}"
    post = client.post("/wmv/api/publish/posts", json=video_post(), headers=BEARER).json()
    failed = client.get(f"/wmv/api/publish/posts/{post['id']}", headers=BEARER).json()
    assert failed["status"] == "failed"
    assert TOKEN not in json.dumps(failed)
    assert "<token>" in failed["error"]


@pytest.mark.parametrize(("caption", "expected"), [
    ("   ", "Write a caption"),
    ("x" * 2201, "2200"),
    (" ".join(f"#tag{i}" for i in range(31)), "30 hashtags"),
])
def test_should_reject_a_caption_instagram_would_refuse(client: TestClient, meta: FakeMeta, caption: str,
                                                        expected: str) -> None:
    response = client.post("/wmv/api/publish/posts", json=video_post(caption=caption), headers=BEARER)
    assert response.status_code == 400
    assert expected in response.json()["detail"]
    assert meta.calls == []


def test_should_reject_a_video_outside_the_library(client: TestClient) -> None:
    response = client.post("/wmv/api/publish/posts", json=video_post(key="../secret.mp4"), headers=BEARER)
    assert response.status_code == 400


def test_should_mark_a_post_failed_when_a_restart_cut_it_off(db: WMVDB, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(publish, "_spawn", lambda _post_id: None)  # never finishes
    post = publish.start_post(db, "video", VIDEO, "caption")
    later = post["updated_at"] + publish.STALE_POST_SECONDS + 1
    monkeypatch.setattr(publish, "_now", lambda: later)
    assert publish.posts_by_item(db)[f"video:{VIDEO}"]["status"] == "failed"


# ── Budgets ──

def boost_body(**extra: object) -> dict:
    return {"ig_media_id": MEDIA_ID, "audience": "dubai_afterwork", "daily_inr": 150, "days": 3, "title": "Demo", **extra}


def test_should_keep_a_paused_campaign_as_needs_ad_when_meta_refuses_the_ad(client: TestClient, meta: FakeMeta) -> None:
    boost = client.post("/wmv/api/publish/boosts", json=boost_body(), headers=BEARER).json()
    assert (boost["status"], boost["campaign_id"], boost["adset_id"], boost["ad_id"]) == (
        "needs_ad", "52500000000000001", "52500000000000002", "")
    assert DEV_MODE_ERROR in boost["error"]
    campaign = next(p for m, path, p in meta.calls if path == f"act_{ACCOUNT}/campaigns")
    adset = next(p for m, path, p in meta.calls if path == f"act_{ACCOUNT}/adsets")
    assert (campaign["status"], adset["status"]) == ("PAUSED", "PAUSED")
    assert adset["daily_budget"] == "15000"  # ₹150 in paise
    targeting = json.loads(adset["targeting"])
    assert (targeting["age_min"], targeting["age_max"]) == (25, 38)
    assert targeting["geo_locations"]["cities"] == [{"key": "368", "radius": 25, "distance_unit": "kilometer"}]


def test_should_attach_the_ad_when_meta_allows_it(client: TestClient, meta: FakeMeta) -> None:
    meta.refuse_ad = False
    boost = client.post("/wmv/api/publish/boosts", json=boost_body(), headers=BEARER).json()
    assert (boost["status"], boost["ad_id"]) == ("ready", "52500000000000004")
    creative = next(p for m, path, p in meta.calls if path == f"act_{ACCOUNT}/adcreatives")
    assert creative["source_instagram_media_id"] == MEDIA_ID
    assert json.loads(creative["call_to_action"]) == {"type": "LEARN_MORE", "value": {"link": "https://wheresmyvibe.com/dubai"}}
    assert "utm_content=dubai_afterwork" in creative["url_tags"]


@pytest.mark.parametrize("change", [{"daily_inr": 50}, {"daily_inr": 501}, {"days": 15}, {"audience": "nobody"}])
def test_should_refuse_a_boost_outside_the_limits(client: TestClient, meta: FakeMeta, change: dict) -> None:
    response = client.post("/wmv/api/publish/boosts", json=boost_body(**change), headers=BEARER)
    assert response.status_code == 400
    assert not [c for c in meta.calls if c[0] == "POST"]


def test_should_build_scene_and_expat_audiences_as_one_any_of_group() -> None:
    comedy = publish.targeting_spec("bangalore_comedy")
    assert comedy["flexible_spec"] == [{"interests": [{"id": "6003273904571", "name": "Stand-up comedy"}]}]
    assert comedy["geo_locations"]["cities"][0]["key"] == "1017930"
    expats = publish.targeting_spec("dubai_newcomers")["flexible_spec"]
    assert len(expats) == 1 and set(expats[0]) == {"behaviors", "life_events"}
    assert "flexible_spec" not in publish.targeting_spec("dubai_afterwork")
    assert len(publish.targeting_spec("both_budget")["geo_locations"]["cities"]) == 2


def test_should_list_campaigns_with_spend_and_flag_the_missing_ad(client: TestClient, meta: FakeMeta) -> None:
    client.post("/wmv/api/publish/boosts", json=boost_body(), headers=BEARER)
    listed = client.get("/wmv/api/publish/campaigns", headers=BEARER).json()["campaigns"][0]
    assert (listed["needs_ad"], listed["from_library"], listed["audience"]) == (True, True, "dubai_afterwork")
    assert (listed["spend_inr"], listed["impressions"], listed["link_clicks"]) == (42.5, 900, 12)
    assert listed["adsets"][0]["daily_inr"] == 150.0
    meta.campaign_ads = [{"id": "52500000000000009", "name": "Demo ad", "effective_status": "ACTIVE"}]
    assert client.get("/wmv/api/publish/campaigns", headers=BEARER).json()["campaigns"][0]["needs_ad"] is False


def test_should_not_switch_on_a_campaign_that_has_no_ad(client: TestClient, meta: FakeMeta) -> None:
    response = client.post("/wmv/api/publish/campaigns/52500000000000001/status", json={"active": True}, headers=BEARER)
    assert response.status_code == 400
    assert "no ad yet" in response.json()["detail"]
    assert not [c for c in meta.calls if c[0] == "POST"]


def test_should_switch_a_campaign_and_its_ad_sets_on_and_off(client: TestClient, meta: FakeMeta) -> None:
    meta.campaign_ads = [{"id": "52500000000000009"}]
    assert client.post("/wmv/api/publish/campaigns/52500000000000001/status", json={"active": True},
                       headers=BEARER).json()["status"] == "ACTIVE"
    switched = [(path, p["status"]) for m, path, p in meta.calls if m == "POST"]
    assert switched == [("52500000000000001", "ACTIVE"), ("52500000000000002", "ACTIVE")]
    assert client.post("/wmv/api/publish/campaigns/52500000000000001/status", json={"active": False},
                       headers=BEARER).json()["status"] == "PAUSED"


def test_should_change_a_budget_only_inside_the_limits(client: TestClient, meta: FakeMeta) -> None:
    assert client.patch("/wmv/api/publish/adsets/52500000000000002", json={"daily_inr": 900}, headers=BEARER).status_code == 400
    assert client.patch("/wmv/api/publish/adsets/52500000000000002", json={}, headers=BEARER).status_code == 400
    assert client.patch("/wmv/api/publish/adsets/52500000000000002", json={"daily_inr": 200, "end_in_days": 5},
                        headers=BEARER).status_code == 200
    change = next(p for m, path, p in meta.calls if m == "POST" and path == "52500000000000002")
    assert change["daily_budget"] == "20000"
    assert change["end_time"].endswith("+0000")


def test_should_refuse_to_touch_a_campaign_from_another_ad_account(client: TestClient, meta: FakeMeta) -> None:
    meta.owner = "999999999"
    response = client.post("/wmv/api/publish/campaigns/52500000000000001/status", json={"active": False}, headers=BEARER)
    assert response.status_code == 400
    assert "not in the WMV ad account" in response.json()["detail"]
    assert not [c for c in meta.calls if c[0] == "POST"]


def test_should_say_publishing_is_off_when_no_token_is_set(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "IG_ACCESS_TOKEN", "")
    assert client.get("/wmv/api/publish/state").json()["configured"] is False
    response = client.post("/wmv/api/publish/posts", json=video_post(), headers=BEARER)
    assert response.status_code == 400
    assert "not set up" in response.json()["detail"]


# ── Scheduled boosts, trial reels, the posts list and the Post & Ads page ──

def _later(**delta: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).replace(microsecond=0).isoformat()


def _boost_body(**extra: object) -> dict:
    return {"ig_media_id": MEDIA_ID, "audience": "dubai_afterwork", "daily_inr": 100, "days": 3, **extra}


def _sent(meta: FakeMeta, method: str, path: str) -> list[dict]:
    return [params for m, p, params in meta.calls if m == method and p == path]


def test_should_start_and_end_a_scheduled_boost_at_the_chosen_time(client: TestClient, meta: FakeMeta) -> None:
    meta.refuse_ad = False
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=18)

    boost = client.post("/wmv/api/publish/boosts", json=_boost_body(start_at=start.isoformat()), headers=BEARER).json()

    adset = _sent(meta, "POST", f"act_{ACCOUNT}/adsets")[0]
    assert adset["start_time"] == start.strftime("%Y-%m-%dT%H:%M:%S+0000")
    assert adset["end_time"] == (start + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S+0000")
    assert adset["status"] == "PAUSED"
    assert boost["status"] == "ready"
    assert boost["start_at"] == adset["start_time"]
    assert boost["end_at"] == adset["end_time"]


def test_should_switch_a_boost_on_only_when_asked(client: TestClient, meta: FakeMeta) -> None:
    meta.refuse_ad = False

    boost = client.post("/wmv/api/publish/boosts", json=_boost_body(start_at=_later(hours=18), activate=True),
                        headers=BEARER).json()

    assert boost["status"] == "active"
    assert _sent(meta, "POST", "52500000000000001") == [{"status": "ACTIVE", "access_token": TOKEN}]
    assert _sent(meta, "POST", "52500000000000002") == [{"status": "ACTIVE", "access_token": TOKEN}]


def test_should_leave_a_boost_paused_when_meta_refuses_the_ad_even_if_asked_to_switch_on(client: TestClient,
                                                                                         meta: FakeMeta) -> None:
    boost = client.post("/wmv/api/publish/boosts", json=_boost_body(activate=True), headers=BEARER).json()

    assert boost["status"] == "needs_ad"
    assert _sent(meta, "POST", "52500000000000001") == []


@pytest.mark.parametrize("start_at", ["tomorrow", "2026-11-29T09:00:00", _later(minutes=2), _later(days=31),
                                      _later(days=-1)])
def test_should_refuse_a_start_time_it_cannot_use(client: TestClient, meta: FakeMeta, start_at: str) -> None:
    reply = client.post("/wmv/api/publish/boosts", json=_boost_body(start_at=start_at), headers=BEARER)

    assert reply.status_code == 400
    assert "start time" in reply.json()["detail"]
    assert _sent(meta, "POST", f"act_{ACCOUNT}/campaigns") == []


def test_should_move_a_start_and_keep_the_length(client: TestClient, meta: FakeMeta) -> None:
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=20)

    reply = client.patch("/wmv/api/publish/adsets/52500000000000002", json={"start_at": start.isoformat()},
                         headers=BEARER)

    assert reply.status_code == 200
    change = _sent(meta, "POST", "52500000000000002")[0]
    assert change["start_time"] == start.strftime("%Y-%m-%dT%H:%M:%S+0000")
    assert change["end_time"] == (start + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S+0000")


def test_should_not_move_start_and_end_in_one_call(client: TestClient) -> None:
    reply = client.patch("/wmv/api/publish/adsets/52500000000000002",
                         json={"start_at": _later(hours=20), "end_in_days": 2}, headers=BEARER)

    assert reply.status_code == 400


@pytest.mark.parametrize(("status", "adset_status", "start", "end", "expected"), [
    ("ACTIVE", "ACTIVE", {"hours": 5}, {"days": 3}, "scheduled"),
    ("ACTIVE", "ACTIVE", {"hours": -5}, {"days": 3}, "running"),
    ("PAUSED", "PAUSED", {"hours": 5}, {"days": 3}, "paused"),
    ("ACTIVE", "PAUSED", {"hours": -5}, {"days": 3}, "paused"),
    ("ACTIVE", "ACTIVE", {"days": -4}, {"days": -1}, "finished"),
    ("PAUSED", "PAUSED", {"days": -4}, {"days": -1}, "finished"),
])
def test_should_name_the_phase_of_a_campaign(status: str, adset_status: str, start: dict, end: dict,
                                             expected: str) -> None:
    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    stamp = lambda delta: (now + timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%S+0000")  # noqa: E731
    adsets = [{"status": adset_status, "start_time": stamp(start), "end_time": stamp(end)}]

    assert publish.campaign_phase(status, adsets, now) == expected


def test_should_send_trial_settings_only_for_a_trial_reel(client: TestClient, meta: FakeMeta) -> None:
    body = {"kind": "video", "key": VIDEO, "caption": "Tonight is allowed."}

    plain = client.post("/wmv/api/publish/posts", json=body, headers=BEARER).json()
    trial = client.post("/wmv/api/publish/posts", json={**body, "again": True, "trial": "manual"}, headers=BEARER).json()

    containers = _sent(meta, "POST", f"{IG_USER}/media")
    assert "trial_params" not in containers[0]
    assert json.loads(containers[1]["trial_params"]) == {"graduation_strategy": "MANUAL"}
    assert (plain["trial"], trial["trial"]) == ("", "manual")


def test_should_refuse_a_trial_carousel(client: TestClient) -> None:
    reply = client.post("/wmv/api/publish/posts", headers=BEARER, json={
        "kind": "carousel", "key": CID, "caption": "x", "city": "dubai", "style": STYLES[0], "hook": "a",
        "trial": "auto"})

    assert reply.status_code == 400
    assert "trial" in reply.json()["detail"]


def test_should_list_posts_newest_first_with_their_boosts(client: TestClient, meta: FakeMeta) -> None:
    meta.refuse_ad = False
    body = {"kind": "video", "key": VIDEO, "caption": "Tonight is allowed."}
    first = client.post("/wmv/api/publish/posts", json=body, headers=BEARER).json()
    second = client.post("/wmv/api/publish/posts", json={**body, "again": True}, headers=BEARER).json()
    client.post("/wmv/api/publish/boosts", json=_boost_body(post_id=first["id"]), headers=BEARER)

    posts = client.get("/wmv/api/publish/posts", headers=BEARER).json()["posts"]

    assert [p["id"] for p in posts] == [second["id"], first["id"]]
    assert posts[0]["boosts"] == []
    assert [b["audience"] for b in posts[1]["boosts"]] == ["dubai_afterwork"]


def test_should_require_a_login_to_list_posts(client: TestClient) -> None:
    assert client.get("/wmv/api/publish/posts").status_code == 401


def test_should_add_the_new_columns_to_tables_made_before_them(db: WMVDB) -> None:
    db.conn.executescript("""
        DROP TABLE IF EXISTS ig_posts; DROP TABLE IF EXISTS ad_boosts;
        CREATE TABLE ig_posts (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, item_key TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '', city TEXT NOT NULL DEFAULT '', style TEXT NOT NULL DEFAULT '',
            hook TEXT NOT NULL DEFAULT '', caption TEXT NOT NULL, quality TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', ig_media_id TEXT NOT NULL DEFAULT '',
            permalink TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL);
        CREATE TABLE ad_boosts (id INTEGER PRIMARY KEY AUTOINCREMENT, post_id INTEGER, ig_media_id TEXT NOT NULL,
            audience TEXT NOT NULL, daily_inr INTEGER NOT NULL, days INTEGER NOT NULL, link TEXT NOT NULL,
            campaign_id TEXT NOT NULL DEFAULT '', adset_id TEXT NOT NULL DEFAULT '', ad_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL);
        INSERT INTO ig_posts(kind, item_key, caption, status, created_at, updated_at) VALUES('video','a.mp4','c','published',1,1);
    """)

    publish.ensure_schema(db)
    publish.ensure_schema(db)  # running it again must not fail

    assert publish.list_posts(db)[0]["trial"] == ""
    columns = {row[1] for row in db.conn.execute("PRAGMA table_info(ad_boosts)")}
    assert {"start_at", "end_at"} <= columns


def test_should_serve_the_post_and_ads_page_and_link_it_from_the_menu(client: TestClient) -> None:
    page = client.get("/wmv/publish")

    assert page.status_code == 200
    assert "data-pb-page" in page.text
    assert "['publish', 'Post & Ads']" in client.get("/wmv/nav.js").text
    assert "mountPage" in client.get("/wmv/publish.js").text


def test_should_send_a_visitor_to_the_login_when_the_site_is_closed(client: TestClient,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "WMV_AUTH_DISABLED", False)

    reply = client.get("/wmv/publish", follow_redirects=False)

    assert (reply.status_code, reply.headers["location"]) == (303, "/wmv/login")


UPLOAD_REFUSED = {"debug_info": {"retriable": False, "type": "ProcessingFailedError", "message": "Request processing failed"}}


def test_should_still_post_when_the_upload_answers_400_but_instagram_has_the_file(client: TestClient,
                                                                                    meta: FakeMeta) -> None:
    meta.upload_reply = httpx.Response(400, json=UPLOAD_REFUSED)

    post = client.post("/wmv/api/publish/posts", json=video_post(), headers=BEARER).json()

    done = client.get(f"/wmv/api/publish/posts/{post['id']}", headers=BEARER).json()
    assert (done["status"], done["ig_media_id"]) == ("published", MEDIA_ID)


def test_should_fail_with_both_reasons_when_the_upload_and_the_container_fail(client: TestClient,
                                                                               meta: FakeMeta) -> None:
    meta.upload_reply = httpx.Response(400, json=UPLOAD_REFUSED)
    meta.container_status = "ERROR"

    post = client.post("/wmv/api/publish/posts", json=video_post(), headers=BEARER).json()

    done = client.get(f"/wmv/api/publish/posts/{post['id']}", headers=BEARER).json()
    assert done["status"] == "failed"
    assert "Request processing failed" in done["error"]
    assert "could not be read" in done["error"]
    assert _sent(meta, "POST", f"{IG_USER}/media_publish") == []
