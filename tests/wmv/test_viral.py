"""Viral finder: scoring, handle normalisation, scan job (mock provider + a failing handle), upsert, routes, seed."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import config, jobs, profile, store, viral, viral_scan, viral_seed, viral_store
from reels_kg.wmv.db import WMVDB
from reels_kg.wmv.profile import NormalizedMedia, ProviderError

from .content_helpers import cdb, mock_providers  # noqa: F401

BEARER = {"Authorization": "Bearer test-token-123"}


def media(code: str, views: int | None, kind: str = "reel", caption: str | None = "Line one\nline two",
          likes: int | None = 10, comments: int | None = 2) -> NormalizedMedia:
    return NormalizedMedia(shortcode=code, permalink=f"https://www.instagram.com/reel/{code}/", media_type=kind,
                           caption=caption, hashtags=[], posted_at="2026-10-01T00:00:00+00:00",
                           video_duration_seconds=20.0, views=views, likes=likes, comments=comments,
                           thumbnail_url=None, owner="x")


def reels(views: list[int | None], kind: str = "reel") -> list[NormalizedMedia]:
    return [media(f"C{i}", v, kind) for i, v in enumerate(views)]


# ── scoring ──

def test_median_odd_sample():
    s = viral.score_creator(reels([100, 100, 100, 100, 900]))
    assert s.median_views == 100 and s.reels[0].score == 9.0 and s.reels[0].outlier


def test_median_even_sample_averages_middle_two():
    s = viral.score_creator(reels([100, 200, 300, 400, 500, 600]))
    assert s.median_views == 350 and s.sample == 6


def test_missing_views_are_skipped():
    s = viral.score_creator(reels([100, None, 100, 100, 100, 100]))
    assert s.sample == 5 and s.note == ""


def test_images_and_carousels_are_skipped():
    items = reels([100] * 5) + [media("IMG", 99999, "image"), media("CAR", 99999, "carousel")]
    s = viral.score_creator(items)
    assert s.sample == 5 and all(r.shortcode.startswith("C") for r in s.reels)


def test_too_few_reels_returns_note_not_scores():
    s = viral.score_creator(reels([100, 200, 300, 400]))
    assert s.reels == [] and s.median_views is None and "Too few reels" in s.note and s.sample == 4


def test_zero_median_returns_note():
    s = viral.score_creator(reels([0, 0, 0, 0, 500]))
    assert s.reels == [] and "zero" in s.note


def test_duplicate_shortcodes_count_once():
    s = viral.score_creator(reels([100] * 4) + [media("C0", 100)])
    assert s.sample == 4 and s.note


def test_outlier_flag_threshold_and_default():
    s = viral.score_creator(reels([100, 100, 100, 100, 100, 300, 299]))
    flags = {r.shortcode: r.outlier for r in s.reels}
    assert flags["C5"] is True and flags["C6"] is False
    assert viral.score_creator(reels([100] * 5 + [150]), min_score=1.5).reels[0].outlier


def test_ranked_highest_first_and_engagement():
    s = viral.score_creator(reels([100, 100, 100, 100, 200, 400]))
    assert [r.score for r in s.reels] == sorted((r.score for r in s.reels), reverse=True)
    assert s.reels[0].engagement == pytest.approx(0.03, abs=1e-4)  # (10 + 2) / 400


@pytest.mark.parametrize("likes,comments,views,expected", [(10, 5, 100, 0.15), (None, None, 100, None),
                                                          (5, None, 100, 0.05), (5, 5, 0, None), (5, 5, None, None)])
def test_engagement_rate(likes, comments, views, expected):
    assert viral.engagement_rate(likes, comments, views) == expected


def test_hook_is_first_nonempty_caption_line():
    assert viral.hook_of("\n  \nHello there\nmore") == "Hello there"
    assert viral.hook_of(None) == "" and viral.hook_of("") == ""


# ── handle normalisation ──

@pytest.mark.parametrize("raw,expected", [
    ("@Some.Creator", "some.creator"), ("  Mock_Creator ", "mock_creator"),
    ("https://www.instagram.com/Some_Creator/", "some_creator"), ("instagram.com/a.b/reels/", "a.b")])
def test_normalize_handle(raw, expected):
    assert viral.normalize_handle(raw) == expected


@pytest.mark.parametrize("raw", ["", "bad handle!", "https://www.instagram.com/reel/ABC/", "https://tiktok.com/@a"])
def test_normalize_handle_rejects(raw):
    with pytest.raises(viral.HandleError):
        viral.normalize_handle(raw)


# ── scan job ──

class FlakyProvider:
    """The mock provider, except `private_one` is private and `gone_one` is not found."""

    def __init__(self) -> None:
        from reels_kg.wmv.mock_providers import MockInstagramProvider
        self.inner = MockInstagramProvider()

    def fetch_profile(self, username: str):
        if username == "private_one":
            raise ProviderError("account_private", "account is private")
        if username == "gone_one":
            raise ProviderError("account_not_found", "no profile returned")
        return self.inner.fetch_profile(username)

    def __getattr__(self, name: str):
        return getattr(self.inner, name)


@pytest.fixture
def flaky(monkeypatch):
    monkeypatch.setattr(profile, "get_provider", FlakyProvider)


def scan(db: WMVDB, **payload) -> dict:
    job_id = jobs.enqueue(db, "viral_scan", payload)
    jobs.drain(db)
    return store.get_job(db, job_id)


def test_scan_job_finds_outliers_and_costs(cdb, mock_providers, flaky):  # noqa: F811
    job = scan(cdb, handles=["alpha"], per_creator=30)
    r = job["result"]
    assert job["status"] == "done" and r["posts_pulled"] == 13
    assert r["estimated_cost_usd"] == pytest.approx(13 * config.APIFY_POSTS_UNIT_COST_USD, abs=1e-4)
    finds = viral_store.list_finds(cdb, "new")
    assert [f["views"] for f in finds] == [1_200_000, 610_000, 230_000]
    assert finds[0]["handle"] == "alpha" and finds[0]["sample"] == 12 and finds[0]["median_views"] == 46_000
    row = cdb.conn.execute("SELECT * FROM viral_watchlist WHERE handle='alpha'").fetchone()
    assert row["median_views"] == 46_000 and row["followers"] == 50_000 and row["last_scanned_at"]


def test_one_failing_handle_does_not_fail_the_scan(cdb, mock_providers, flaky):  # noqa: F811
    job = scan(cdb, handles=["private_one", "alpha", "gone_one"])
    by = {h["handle"]: h for h in job["result"]["handles"]}
    assert job["status"] == "done" and job["result"]["failed"] == 2
    assert by["private_one"]["status"] == "error" and "account_private" in by["private_one"]["error"]
    assert by["gone_one"]["status"] == "error" and by["alpha"]["status"] == "ok" and by["alpha"]["new_finds"] == 3
    assert len(job["result"]["lines"]) == 3


def test_scan_respects_hard_cap_and_per_creator(cdb, mock_providers, flaky):  # noqa: F811
    job = scan(cdb, handles=[f"h{i}" for i in range(25)], per_creator=5000)
    assert len(job["result"]["handles"]) == viral_scan.MAX_HANDLES and job["result"]["per_creator"] == 60


def test_too_few_reels_handle_gets_a_note(cdb, mock_providers, monkeypatch):  # noqa: F811
    class Few(FlakyProvider):
        def list_run_items(self, dataset_id, offset, limit):
            items, n = self.inner.list_run_items(dataset_id, offset, limit)
            return items[:3], n

    monkeypatch.setattr(profile, "get_provider", Few)
    entry = scan(cdb, handles=["few"])["result"]["handles"][0]
    assert entry["status"] == "too_few" and "Too few reels" in entry["line"] and viral_store.list_finds(cdb, "all") == []


def test_rescan_updates_numbers_but_keeps_status(cdb, mock_providers, flaky):  # noqa: F811
    scan(cdb, handles=["alpha"])
    top = viral_store.list_finds(cdb, "new")[0]
    cdb.conn.execute("UPDATE viral_finds SET views=1, score=0.1, status='idea', idea_id=7 WHERE shortcode=?", (top["shortcode"],))
    cdb.conn.commit()
    r = scan(cdb, handles=["alpha"])["result"]
    again = viral_store.get_find(cdb, top["shortcode"])
    assert again["views"] == 1_200_000 and again["score"] == top["score"]
    assert again["status"] == "idea" and again["idea_id"] == 7 and again["found_at"] == top["found_at"]
    assert r["new_finds"] == 0 and cdb.conn.execute("SELECT COUNT(*) FROM viral_finds").fetchone()[0] == 3


# ── routes ──

@pytest.fixture
def client(wmv_config, mock_providers, flaky, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "WMV_WORKER", False)
    with TestClient(app, base_url="http://testserver") as c:
        yield c


def drain() -> None:
    db = WMVDB(config.WMV_DB_PATH)
    try:
        jobs.drain(db)
    finally:
        db.close()


def api(client, method: str, path: str, **kw):
    return getattr(client, method)(f"/wmv/api/viral{path}", headers=BEARER, **kw)


@pytest.mark.parametrize("method,path", [("get", ""), ("get", "/watchlist"), ("post", "/watchlist"), ("delete", "/watchlist/x"),
                                         ("post", "/scan"), ("post", "/abc/idea"), ("post", "/abc/dismiss"), ("get", "/seed")])
def test_viral_api_requires_auth(client, method, path):
    assert getattr(client, method)(f"/wmv/api/viral{path}").status_code == 401


def test_page_redirects_without_session_and_renders_with_one(client):
    assert client.get("/wmv/viral", follow_redirects=False).status_code == 303
    client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False)
    res = client.get("/wmv/viral")
    assert res.status_code == 200 and "Viral finder" in res.text and "nav.js" in res.text


def test_nav_links_to_viral_finder(client):
    assert "'viral', 'Viral finder'" in client.get("/wmv/nav.js").text


def test_watchlist_add_list_remove(client):
    res = api(client, "post", "/watchlist", json={"handles": ["@Alpha", "https://www.instagram.com/beta/", "alpha"]})
    assert res.status_code == 201 and res.json()["added"] == ["alpha", "beta"]
    again = api(client, "post", "/watchlist", json={"handles": ["ALPHA"]}).json()
    assert again["added"] == [] and again["existing"] == ["alpha"]
    listing = api(client, "get", "/watchlist").json()
    assert [i["handle"] for i in listing["items"]] == ["alpha", "beta"] and listing["max_handles_per_scan"] == 20
    assert api(client, "delete", "/watchlist/@Alpha").json() == {"removed": "alpha"}
    assert api(client, "delete", "/watchlist/alpha").status_code == 404


def test_watchlist_validation_errors(client):
    assert api(client, "post", "/watchlist", json={"handles": ["ok", "bad handle!"]}).status_code == 400
    assert api(client, "get", "/watchlist").json()["items"] == []  # nothing half-added
    assert api(client, "post", "/watchlist", json={"handles": []}).status_code == 422
    assert api(client, "delete", "/watchlist/bad!name").status_code == 400


def test_scan_whole_watchlist_then_list_finds(client):
    api(client, "post", "/watchlist", json={"handles": ["alpha", "private_one"]})
    res = api(client, "post", "/scan", json={})
    assert res.status_code == 202 and sorted(res.json()["handles"]) == ["alpha", "private_one"]
    assert res.json()["estimated_cost_usd"] == pytest.approx(2 * 30 * config.APIFY_POSTS_UNIT_COST_USD, abs=1e-4)
    drain()
    job = client.get(f"/wmv/api/jobs/{res.json()['job_id']}", headers=BEARER).json()
    assert job["status"] == "done" and job["result"]["failed"] == 1
    finds = api(client, "get", "").json()
    assert finds["count"] == 3 and [f["score"] for f in finds["items"]] == sorted((f["score"] for f in finds["items"]), reverse=True)
    assert api(client, "get", "?min_score=20").json()["count"] == 1
    assert api(client, "get", "?handle=@Alpha").json()["count"] == 3 and api(client, "get", "?handle=zzz").json()["count"] == 0


def test_scan_explicit_handles_and_validation(client):
    ok = api(client, "post", "/scan", json={"handles": ["@Alpha", "alpha"], "per_creator": 10, "min_score": 2})
    assert ok.status_code == 202 and ok.json()["handles"] == ["alpha"]
    assert api(client, "post", "/scan", json={"handles": ["bad handle!"]}).status_code == 400
    assert api(client, "post", "/scan", json={"handles": [f"h{i}" for i in range(21)]}).status_code == 400
    assert api(client, "post", "/scan", json={"handles": ["a"], "per_creator": 61}).status_code == 422
    assert api(client, "post", "/scan", json={"handles": ["a"], "min_score": 0.5}).status_code == 422


def test_scan_with_nothing_to_scan_is_400(client):
    assert api(client, "post", "/scan", json={}).status_code == 400


def test_scan_whole_watchlist_caps_at_20(client):
    api(client, "post", "/watchlist", json={"handles": [f"h{i}" for i in range(22)]})
    res = api(client, "post", "/scan", json={}).json()
    assert len(res["handles"]) == 20 and res["skipped"] == 2


def test_list_validation(client):
    assert api(client, "get", "?status=bogus").status_code == 422
    assert api(client, "get", "?handle=bad%20handle!").status_code == 400


def _scanned(client) -> str:
    api(client, "post", "/scan", json={"handles": ["alpha"]})
    drain()
    return api(client, "get", "").json()["items"][0]["shortcode"]


def test_dismiss_moves_find_out_of_new(client):
    code = _scanned(client)
    assert api(client, "post", f"/{code}/dismiss").json()["status"] == "dismissed"
    assert api(client, "get", "").json()["count"] == 2
    assert api(client, "get", "?status=dismissed").json()["count"] == 1
    assert api(client, "post", "/NOPE/dismiss").status_code == 404
    assert api(client, "post", "/bad%20code/dismiss").status_code == 422


def test_make_idea_reuses_from_reel_path_and_marks_find(client):
    code = _scanned(client)
    res = api(client, "post", f"/{code}/idea", json={"content_type": "reel"})
    assert res.status_code == 202 and res.json()["status"] == "idea" and res.json()["job_kind"] == "blueprint"
    job_id = res.json()["job_id"]
    queued = client.get(f"/wmv/api/jobs/{job_id}", headers=BEARER).json()
    assert queued["kind"] == "blueprint" and queued["payload"]["idea_from_ref"]["content_type"] == "reel"
    drain()
    find = api(client, "get", "?status=idea").json()["items"][0]
    assert find["shortcode"] == code and find["idea_job_id"] == job_id and find["idea_id"]


def test_make_idea_errors(client):
    assert api(client, "post", "/NOPE/idea").status_code == 404
    code = _scanned(client)
    assert api(client, "post", f"/{code}/idea", json={"content_type": "bogus"}).status_code == 422


# ── seed ──

def test_seed_proposes_creators_from_saved_reels(cdb):
    for url, creator, views in [("https://x/1", "Alpha", 10), ("https://x/2", "@alpha", 20), ("https://x/3", "beta", 5),
                                ("https://x/4", "bad name!", 1), ("https://x/5", None, 1), ("https://x/6", "gamma", 1)]:
        store.upsert_ref(cdb, url, "instagram", creator=creator, views=views)
    viral_store.add_handles(cdb, ["gamma"])
    got = viral_seed.propose_handles(cdb)
    assert got[0] == {"handle": "alpha", "reels": 2, "views": 30} and [g["handle"] for g in got] == ["alpha", "beta"]
    assert [g["handle"] for g in viral_seed.propose_handles(cdb, skip_watchlisted=False)][-1] == "gamma"


def test_seed_route_and_script_dry_run(client, capsys):
    db = WMVDB(config.WMV_DB_PATH)
    store.ensure_schema(db)
    store.upsert_ref(db, "https://x/1", "instagram", creator="delta", views=5)
    db.close()
    assert api(client, "get", "/seed").json()["items"] == [{"handle": "delta", "reels": 1, "views": 5}]
    assert viral_seed.main(["--dry-run"]) == 0 and "@delta" in capsys.readouterr().out
    assert api(client, "get", "/watchlist").json()["items"] == []
    viral_seed.main(["--apply"])
    assert [i["handle"] for i in api(client, "get", "/watchlist").json()["items"]] == ["delta"]
