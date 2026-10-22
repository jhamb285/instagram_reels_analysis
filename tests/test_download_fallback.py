"""yt-dlp → Apify fallback for Instagram downloads, and retrying failed reels on re-send."""
from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest

from reels_kg import config, download
from reels_kg.db import ReelsDB
from reels_kg.models import ReelStatus
from reels_kg.pipeline import ingest_urls

REEL_URL = "https://www.instagram.com/reel/DbximNrulzn/"
VIDEO_CDN = "https://cdn.example/video.mp4"


def _failing_ytdlp(*args, **kwargs):
    raise subprocess.CalledProcessError(1, "yt_dlp", stderr="Instagram sent an empty media response")


def _apify_transport(items: list[dict], status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if "run-sync-get-dataset-items" in request.url.path:
            assert request.headers["authorization"] == "Bearer test-token"
            assert "token" not in request.url.params
            return httpx.Response(status, json=items)
        return httpx.Response(200, content=b"fake-mp4-bytes")
    return httpx.MockTransport(handler)


@pytest.fixture
def apify(monkeypatch):
    """Route every httpx.Client the download module builds through a mock transport."""
    def install(items: list[dict], status: int = 200) -> None:
        transport = _apify_transport(items, status)
        real_client = httpx.Client
        monkeypatch.setattr(download.httpx, "Client", lambda **kw: real_client(transport=transport))
    monkeypatch.setattr(config, "APIFY_TOKEN", "test-token")
    monkeypatch.setattr(download.subprocess, "run", _failing_ytdlp)
    return install


def test_should_download_reel_through_apify_when_ytdlp_is_refused(tmp_path: Path, apify):
    apify([{"type": "Video", "videoUrl": VIDEO_CDN}])

    path, content_hash = download.download_reel(REEL_URL, tmp_path)

    assert Path(path).read_bytes() == b"fake-mp4-bytes" and content_hash


def test_should_raise_clear_error_when_apify_returns_no_video(tmp_path: Path, apify):
    apify([{"type": "Image", "displayUrl": "https://cdn.example/a.jpg"}])

    with pytest.raises(FileNotFoundError, match="no video"):
        download.download_reel(REEL_URL, tmp_path)


def test_should_raise_clear_error_when_apify_reports_post_error(tmp_path: Path, apify):
    apify([{"error": "not_found", "errorDescription": "Post is private"}])

    with pytest.raises(FileNotFoundError, match="Post is private"):
        download.download_reel(REEL_URL, tmp_path)


def test_should_raise_when_apify_returns_http_error(tmp_path: Path, apify):
    apify([], status=402)

    with pytest.raises(RuntimeError, match="HTTP 402"):
        download.download_reel(REEL_URL, tmp_path)


def test_should_explain_missing_token_when_ytdlp_is_refused(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "APIFY_TOKEN", "")
    monkeypatch.setattr(download.subprocess, "run", _failing_ytdlp)

    with pytest.raises(RuntimeError, match="APIFY_TOKEN"):
        download.download_reel(REEL_URL, tmp_path)


def test_should_not_use_apify_for_tiktok_failures(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "APIFY_TOKEN", "test-token")
    monkeypatch.setattr(download.subprocess, "run", _failing_ytdlp)

    with pytest.raises(subprocess.CalledProcessError):
        download.download_reel("https://www.tiktok.com/@someone/video/7400000000000000000", tmp_path)


def test_should_download_carousel_images_through_apify(tmp_path: Path, apify, monkeypatch):
    monkeypatch.setattr(download.subprocess, "run", lambda *a, **k: None)  # instaloader finds nothing
    apify([{"type": "Sidecar", "images": ["https://cdn.example/1.jpg", "https://cdn.example/2.jpg"]}])

    paths, _ = download.download_carousel("https://www.instagram.com/p/ABC123xyz/", tmp_path)

    assert [Path(p).name for p in paths] == ["ABC123xyz_1.jpg", "ABC123xyz_2.jpg"]


@pytest.fixture
def db(tmp_path: Path) -> ReelsDB:
    reels_db = ReelsDB(tmp_path / "reels.sqlite")
    reels_db.conn.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT)")  # the Kronus brain table migrate() reads
    reels_db.migrate()
    return reels_db


def test_should_reset_failed_reel_to_pending_when_link_is_resent(db: ReelsDB):
    ingest_urls(db, [REEL_URL])
    reel = db.get_reel_by_shortcode("DbximNrulzn")
    db.mark_failed(reel["id"], "empty media response")

    added = ingest_urls(db, [REEL_URL])

    row = db.get_reel_by_shortcode("DbximNrulzn")
    assert (added, row["status"], row["error_message"]) == (1, ReelStatus.PENDING.value, None)


def test_should_not_reset_extracted_reel_when_link_is_resent(db: ReelsDB):
    ingest_urls(db, [REEL_URL])
    reel = db.get_reel_by_shortcode("DbximNrulzn")
    db.update_reel(reel["id"], status=ReelStatus.EXTRACTED.value)

    assert ingest_urls(db, [REEL_URL]) == 0


def test_should_make_thumbnail_only_for_extracted_reels_without_one(db: ReelsDB, tmp_path: Path, monkeypatch):
    from reels_kg import pipeline
    from reels_kg.wmv import reels as wmv_reels

    ingest_urls(db, [REEL_URL, "https://www.instagram.com/reel/OtherReel01/"])
    db.update_reel(db.get_reel_by_shortcode("DbximNrulzn")["id"], status=ReelStatus.EXTRACTED.value)
    video = tmp_path / "DbximNrulzn.mp4"
    video.write_bytes(b"x")
    monkeypatch.setattr(config, "VIDEOS_DIR", tmp_path)
    monkeypatch.setattr(wmv_reels, "make_thumb", lambda media, out: out.write_bytes(b"jpg") or True)

    made = pipeline.stage_thumbs(db, tmp_path / "thumbs")

    assert (made, sorted(p.name for p in (tmp_path / "thumbs").iterdir())) == (1, ["DbximNrulzn.jpg"])


def test_should_keep_slide_order_when_carousel_has_ten_or_more_slides(tmp_path: Path, monkeypatch):
    shortcode = "ABC123"
    slide_dir = tmp_path / shortcode
    slide_dir.mkdir()
    for i in range(1, 12):
        (slide_dir / f"{shortcode}_{i}.jpg").write_bytes(f"slide {i}".encode())

    def instaloader_noop(*args, **kwargs):
        return None

    monkeypatch.setattr(download.subprocess, "run", instaloader_noop)
    paths, _ = download.download_carousel(f"https://www.instagram.com/p/{shortcode}/", tmp_path)

    assert [Path(p).read_bytes() for p in paths] == [f"slide {i}".encode() for i in range(1, 12)]
