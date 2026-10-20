"""Profile ingest: parse-profile-url, normalize (Kashify Apify fixtures), Apify REST via httpx.MockTransport, ranking."""
from __future__ import annotations

import json

import httpx
import pytest

from reels_kg.wmv import config, profile, store
from reels_kg.wmv.profile import ApifyProvider, NormalizedMedia, ProviderError, RunHandle

from .content_helpers import FIXTURES, KASHIFY_FIXTURES, cdb  # noqa: F401


@pytest.mark.parametrize("raw,expected", [
    ("@Some.Creator", (True, "some.creator")), ("some_creator", (True, "some_creator")),
    ("https://www.instagram.com/some_creator/", (True, "some_creator")),
    ("instagram.com/some_creator/reels/", (True, "some_creator")), ("m.instagram.com/a.b", (True, "a.b")),
    ("", (False, "empty")), ("bad handle!", (False, "invalid_username")),
    ("https://www.instagram.com/reel/ABC/", (False, "post_url")), ("https://www.instagram.com/reels/", (False, "invalid_username")),
    ("https://www.instagram.com/explore/", (False, "invalid_username")), ("https://tiktok.com/@a", (False, "not_instagram")),
    ("https://www.instagram.com/name/p/CODE/", (False, "post_url")), ("https://www.instagram.com/name/x/y", (False, "invalid_url")),
    ("https://www.instagram.com/", (False, "invalid_username")),
])
def test_parse_profile_input(raw, expected):
    assert profile.parse_profile_input(raw) == expected


def _kashify(name: str) -> list:
    path = KASHIFY_FIXTURES / name
    if not path.exists():
        pytest.skip("Kashify fixtures not on this machine")
    return json.loads(path.read_text())


def test_normalize_kashify_posts_fixture():
    media = [m for m in (profile.normalize_apify_post(i) for i in _kashify("apify-posts.json")) if m]
    assert media and all(m.shortcode and m.permalink.startswith("https://") for m in media)
    assert {m.media_type for m in media} <= {"reel", "video", "image", "carousel"}


def test_normalize_kashify_single_post():
    item = _kashify("apify-single-post.json")[0]
    m = profile.normalize_apify_post(item)
    assert m is not None and m.views == profile.pick_views(item)


def test_normalize_details():
    m = profile.normalize_apify_post({"type": "Video", "productType": "clips", "url": "https://www.instagram.com/reel/XY/",
                                      "caption": "Hi #Dubai #night", "hashtags": ["#Fun"], "videoViewCount": "12",
                                      "takenAtTimestamp": 0, "videoDuration": 12.345})
    assert m.shortcode == "XY" and m.hashtags == ["dubai", "fun", "night"] and m.views == 12
    assert m.posted_at.startswith("1970") and m.video_duration_seconds == 12.35


@pytest.mark.parametrize("item", [{"type": "Video"}, {"shortCode": "A", "type": "Story"}])
def test_normalize_rejects_incomplete(item):
    assert profile.normalize_apify_post(item) is None


@pytest.mark.parametrize("kind,product,expected", [("Sidecar", None, "carousel"), ("Image", None, "image"),
                                                   ("Video", "clips", "reel"), ("Video", "igtv", "video"), ("x", None, None)])
def test_map_media_type(kind, product, expected):
    assert profile.map_media_type(kind, product) == expected


def _media(code: str, views: int | None, kind: str = "reel") -> NormalizedMedia:
    return NormalizedMedia(code, f"https://www.instagram.com/reel/{code}/", kind, None, [], None, None, views, 1, 1, None, "c")


def test_rank_by_median_flags_viral_and_keeps_top_n():
    media = [_media(f"m{i}", v) for i, v in enumerate([100, 120, 90, 1000, 110])] + [_media("img", 99999, "image"),
                                                                                    _media("nov", None)]
    ranked = profile.rank_by_median(media, 2, viral_ratio=2.0)
    assert [r.media.shortcode for r in ranked] == ["m3", "m1"] and ranked[0].viral and not ranked[1].viral
    assert ranked[0].ratio == pytest.approx(1000 / 110, rel=1e-3)


def test_rank_empty():
    assert profile.rank_by_median([_media("i", 5, "image")], 3) == []


# ── Apify REST through httpx.MockTransport ──

def make_provider(handler, **kw) -> ApifyProvider:
    client = httpx.Client(base_url="https://api.apify.test/v2", transport=httpx.MockTransport(handler))
    return ApifyProvider(token="tok-secret", client=client, retry_delays=[0, 0], sleep=lambda s: None, **kw)


def test_fetch_profile_success_uses_bearer_header_not_query():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/runs"):
            return httpx.Response(201, json={"data": {"id": "r1", "status": "SUCCEEDED", "defaultDatasetId": "d1"}})
        return httpx.Response(200, json=_kashify("apify-profile.json"))

    prof, count = make_provider(handler).fetch_profile("someone")
    assert prof["username"] and count == 1
    assert "apify~instagram-profile-scraper" in str(seen[0].url) and "tok-secret" not in str(seen[0].url)
    assert seen[0].headers["authorization"] == "Bearer tok-secret"


@pytest.mark.parametrize("item,code", [({"error": "not_found"}, "account_not_found"),
                                       ({"error": "private", "errorDescription": "Private"}, "account_private"),
                                       ({"username": "x", "private": True}, "account_private"),
                                       ({"error": "weird"}, "provider_error")])
def test_fetch_profile_errors(item, code):
    def handler(request):
        if request.url.path.endswith("/runs"):
            return httpx.Response(201, json={"data": {"id": "r", "status": "SUCCEEDED", "defaultDatasetId": "d"}})
        return httpx.Response(200, json=[item])

    with pytest.raises(ProviderError) as e:
        make_provider(handler).fetch_profile("x")
    assert e.value.code == code


def test_fetch_profile_empty_and_failed_run():
    with pytest.raises(ProviderError, match="no profile"):
        make_provider(lambda r: httpx.Response(201, json={"data": {"id": "r", "status": "SUCCEEDED", "defaultDatasetId": "d"}})
                      if r.url.path.endswith("/runs") else httpx.Response(200, json=[])).fetch_profile("x")
    with pytest.raises(ProviderError, match="FAILED"):
        make_provider(lambda r: httpx.Response(201, json={"data": {"id": "r", "status": "FAILED"}})).fetch_profile("x")


def test_retries_on_429_then_succeeds():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429)
        return httpx.Response(201, json={"data": {"id": "r9", "status": "RUNNING", "defaultDatasetId": "d9"}})

    run = make_provider(handler).start_posts_run("someone", 30)
    assert run == RunHandle("r9", "d9", "RUNNING", 0) and calls["n"] == 2


def test_persistent_429_is_rate_limited():
    with pytest.raises(ProviderError) as e:
        make_provider(lambda r: httpx.Response(429)).get_run("r1")
    assert e.value.code == "rate_limited" and e.value.retryable


def test_client_errors_are_not_retried():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(401)

    with pytest.raises(ProviderError):
        make_provider(handler).get_run("r1")
    assert calls["n"] == 1


def test_list_items_normalizes_and_abort_is_best_effort():
    def handler(request):
        if request.url.path.endswith("/abort"):
            return httpx.Response(500)
        return httpx.Response(200, json=json.loads((FIXTURES / "profile_posts.json").read_text()))

    provider = make_provider(handler)
    items, raw = provider.list_run_items("d1", 0, 100)
    assert raw == 13 and len(items) == 13
    provider.abort_run("r1")  # 500 swallowed


def test_provider_requires_token(monkeypatch):
    monkeypatch.setattr(config, "APIFY_TOKEN", "")
    with pytest.raises(ProviderError) as e:
        ApifyProvider()
    assert e.value.code == "not_configured"


def test_status_mapping():
    assert profile._map_status("TIMED-OUT") == "TIMED_OUT" and profile._map_status(None) == "RUNNING"


def test_wait_for_run_aborts_on_timeout_and_keeps_partial():
    class Slow:
        aborted = False

        def get_run(self, run_id, wait_seconds=0):
            return RunHandle(run_id, "d", "ABORTED" if self.aborted else "RUNNING")

        def abort_run(self, run_id):
            self.aborted = True

    ticks = iter([0, 0, 100, 400, 400])
    slow = Slow()
    run = profile.wait_for_run(slow, RunHandle("r", "d", "RUNNING"), 200, clock=lambda: next(ticks))
    assert slow.aborted and run.status == "ABORTED" and run.dataset_id == "d"


def test_run_profile_with_mock_provider(cdb, monkeypatch):
    monkeypatch.setattr(config, "WMV_MOCK_PROVIDERS", True)
    queued = []
    outcome = profile.run_profile(cdb, "@mock_creator", 4, enqueue=lambda ref_id, url: queued.append(ref_id) or len(queued))
    assert outcome.pulled == 13 and len(outcome.kept) == 4 and len(queued) == 4
    top = store.get_ref(cdb, outcome.kept[0]["ref_id"])
    assert top["viral_flag"] and top["views"] == 1_200_000 and top["meta"]["rank"] == 1
    assert outcome.cost_usd == pytest.approx(config.APIFY_PROFILE_UNIT_COST_USD + 13 * config.APIFY_POSTS_UNIT_COST_USD)
    assert profile.outcome_json(outcome)["username"] == "mock_creator"


def test_run_profile_does_not_requeue_blueprinted_refs(cdb, monkeypatch):
    monkeypatch.setattr(config, "WMV_MOCK_PROVIDERS", True)
    store.upsert_ref(cdb, "https://www.instagram.com/reel/MOCK11x/", "instagram", status="blueprinted")
    outcome = profile.run_profile(cdb, "mock_creator", 1, enqueue=lambda ref_id, url: 1)
    assert outcome.kept[0]["job_id"] is None


def test_run_profile_rejects_bad_handle(cdb):
    with pytest.raises(ProviderError):
        profile.run_profile(cdb, "https://www.instagram.com/reel/ABC/")


def test_get_provider(monkeypatch):
    monkeypatch.setattr(config, "WMV_MOCK_PROVIDERS", False)
    monkeypatch.setattr(config, "APIFY_TOKEN", "t")
    assert isinstance(profile.get_provider(), ApifyProvider)
