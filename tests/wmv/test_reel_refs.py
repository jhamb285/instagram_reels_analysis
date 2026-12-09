"""Reference packs (reels.py): the slides or frames of a saved post, their paths and URLs, how a pack is built from a
post's own slides, and the /wmv/media/reel-refs route that serves them. ffmpeg is faked: no real media is touched."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import config, reels

from .content_helpers import mock_providers  # noqa: F401
from .look_helpers import CODE, make_pack, refs_dir  # noqa: F401

BEARER = {"Authorization": "Bearer test-token-123"}


# ── ref_files / ref_urls / ref_path ──

def test_should_list_only_two_digit_jpegs_in_order(refs_dir):
    make_pack(refs_dir, count=3)
    (refs_dir / CODE / "notes.txt").write_text("x")
    (refs_dir / CODE / "1.jpg").write_bytes(b"x")
    (refs_dir / CODE / "02.png").write_bytes(b"x")

    assert [p.name for p in reels.ref_files(CODE)] == ["01.jpg", "02.jpg", "03.jpg"]


@pytest.mark.parametrize("shortcode", [None, "", "../etc", "bad code", "-lead"])
def test_should_list_nothing_for_an_odd_shortcode(refs_dir, shortcode):
    assert reels.ref_files(shortcode) == []


def test_should_list_nothing_when_the_pack_folder_is_missing(refs_dir):
    assert reels.ref_files("NOPACK1") == []


def test_should_give_site_relative_urls_for_every_slide(refs_dir):
    make_pack(refs_dir, count=2)

    assert reels.ref_urls(CODE) == [f"media/reel-refs/{CODE}/01.jpg", f"media/reel-refs/{CODE}/02.jpg"]


def test_should_resolve_one_file_of_a_pack(refs_dir):
    make_pack(refs_dir, count=2)

    assert reels.ref_path(CODE, "02.jpg") == refs_dir / CODE / "02.jpg"


@pytest.mark.parametrize("code,name", [("../x", "01.jpg"), (CODE, "../01.jpg"), (CODE, "1.jpg"), (CODE, "01.png"), (CODE, "99.jpg"),
                                       ("NOPACK1", "01.jpg"), (CODE, "01.jpg/..")])
def test_should_refuse_bad_names_and_missing_files(refs_dir, code, name):
    make_pack(refs_dir, count=2)

    assert reels.ref_path(code, name) is None


# ── slide_paths ──

def make_post_slides(root: Path, shortcode: str = CODE, count: int = 3) -> list[Path]:
    folder = root / shortcode
    folder.mkdir(parents=True)
    paths = []
    for n in range(1, count + 1):
        path = folder / f"{shortcode}_{n}.jpg"
        path.write_bytes(f"slide {n}".encode())
        paths.append(path)
    return paths


def test_should_find_a_posts_slides_in_posting_order_in_its_folder(tmp_path):
    slides = make_post_slides(tmp_path / "videos", count=11)

    found = reels.slide_paths(CODE, None, [tmp_path / "videos"])

    assert found == slides and found[-1].name == f"{CODE}_11.jpg"


def test_should_prefer_the_stored_list_of_slides(tmp_path):
    slides = make_post_slides(tmp_path / "videos", count=3)

    found = reels.slide_paths(CODE, json.dumps([str(slides[2]), str(slides[0])]), [])

    assert found == [slides[2], slides[0]]


def test_should_fall_back_to_the_folder_when_the_stored_list_is_stale(tmp_path):
    slides = make_post_slides(tmp_path / "videos", count=2)

    found = reels.slide_paths(CODE, json.dumps([str(tmp_path / "gone.jpg")]), [tmp_path / "videos"])

    assert found == slides


def test_should_find_no_slides_for_a_video_or_an_unknown_post(tmp_path):
    (tmp_path / "videos").mkdir()
    (tmp_path / "videos" / f"{CODE}.mp4").write_bytes(b"v")

    assert reels.slide_paths(CODE, None, [tmp_path / "videos"]) == []


# ── make_ref_pack (the code that builds refs from a post's slides) ──

@pytest.fixture
def fake_frames(monkeypatch):
    """Stands in for ffmpeg: writes the source's bytes (or a marker) to the target and records every call."""
    calls: list[dict] = []

    def frame(media: Path, out: Path, width: int, seek: float | None = None) -> bool:
        calls.append({"media": media, "out": out.name, "width": width, "seek": seek})
        out.write_bytes(media.read_bytes() if media.suffix == ".jpg" else b"FRAME")
        return True

    monkeypatch.setattr(reels, "_ref_frame", frame)
    monkeypatch.setattr(reels, "_video_seconds", lambda media: 16.0)
    return calls


def test_should_build_numbered_jpegs_from_a_posts_slides(tmp_path, fake_frames):
    make_post_slides(tmp_path / "videos", count=3)
    out = tmp_path / "packs"
    out.mkdir()

    made = reels.make_ref_pack(CODE, None, [tmp_path / "videos"], out)

    assert made == 3 and sorted(p.name for p in (out / CODE).iterdir()) == ["01.jpg", "02.jpg", "03.jpg"]
    assert {c["width"] for c in fake_frames} == {reels.REF_WIDTH}


def test_should_keep_the_slide_order_in_the_pack(tmp_path, fake_frames):
    make_post_slides(tmp_path / "videos", count=3)
    out = tmp_path / "packs"
    out.mkdir()

    reels.make_ref_pack(CODE, None, [tmp_path / "videos"], out)

    assert [(out / CODE / f"0{n}.jpg").read_bytes() for n in (1, 2, 3)] == [b"slide 1", b"slide 2", b"slide 3"]


def test_should_use_at_most_twenty_slides(tmp_path, fake_frames):
    make_post_slides(tmp_path / "videos", count=reels.REF_MAX_SLIDES + 4)
    out = tmp_path / "packs"
    out.mkdir()

    assert reels.make_ref_pack(CODE, None, [tmp_path / "videos"], out) == reels.REF_MAX_SLIDES


def test_should_not_rebuild_a_pack_that_exists(tmp_path, fake_frames):
    make_post_slides(tmp_path / "videos")
    out = tmp_path / "packs"
    make_pack(out)

    assert (reels.make_ref_pack(CODE, None, [tmp_path / "videos"], out), fake_frames) == (0, [])


def test_should_build_nothing_for_a_bad_shortcode(tmp_path, fake_frames):
    out = tmp_path / "packs"
    out.mkdir()

    assert reels.make_ref_pack("../evil", None, [tmp_path], out) == 0


def test_should_build_nothing_when_there_is_no_local_media(tmp_path, fake_frames):
    out = tmp_path / "packs"
    out.mkdir()

    assert (reels.make_ref_pack(CODE, None, [tmp_path / "nowhere"], out), (out / CODE).exists()) == (0, False)


def test_should_take_eight_evenly_spaced_frames_of_a_reel(tmp_path, fake_frames):
    videos = tmp_path / "videos"
    videos.mkdir()
    (videos / f"{CODE}.mp4").write_bytes(b"video")
    out = tmp_path / "packs"
    out.mkdir()

    made = reels.make_ref_pack(CODE, None, [videos], out)

    assert made == reels.REF_FRAMES
    assert [c["seek"] for c in fake_frames] == [pytest.approx(16.0 * (i + 0.5) / 8) for i in range(8)]
    assert {c["width"] for c in fake_frames} == {reels.REF_FRAME_WIDTH}


def test_should_leave_no_half_built_folder_when_no_frame_is_made(tmp_path, monkeypatch):
    make_post_slides(tmp_path / "videos")
    out = tmp_path / "packs"
    out.mkdir()
    monkeypatch.setattr(reels, "_ref_frame", lambda media, target, width, seek=None: False)

    made = reels.make_ref_pack(CODE, None, [tmp_path / "videos"], out)

    assert (made, list(out.iterdir())) == (0, [])


# ── the route ──

@pytest.fixture
def client(wmv_config, mock_providers, refs_dir, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "WMV_WORKER", False)
    make_pack(refs_dir, count=2)
    (refs_dir.parent / "secret.jpg").write_bytes(b"outside the refs")
    with TestClient(app, base_url="http://testserver") as c:
        yield c


def test_should_serve_a_slide_as_a_cached_jpeg(client):
    res = client.get(f"/wmv/media/reel-refs/{CODE}/02.jpg", headers=BEARER)

    assert (res.status_code, res.content, res.headers["content-type"]) == (200, b"\xff\xd8\xff\xe0slide 2", "image/jpeg")
    assert "max-age=86400" in res.headers["cache-control"]


def test_should_require_a_login_for_a_slide(client):
    assert client.get(f"/wmv/media/reel-refs/{CODE}/01.jpg").status_code == 401


@pytest.mark.parametrize("path", [f"{CODE}/1.jpg", f"{CODE}/03.jpg", f"{CODE}/01.png", "NOPACK1/01.jpg", f"{CODE}/..%2Fsecret.jpg",
                                  f"..%2F{CODE}/01.jpg", "bad%20code/01.jpg"])
def test_should_404_bad_or_missing_names(client, path):
    assert client.get(f"/wmv/media/reel-refs/{path}", headers=BEARER).status_code == 404


def test_should_never_reach_outside_the_pack_through_dot_segments(client):
    res = client.get(f"/wmv/media/reel-refs/{CODE}/../../secret.jpg", headers=BEARER)

    assert res.status_code == 404 and b"outside the refs" not in res.content


def test_should_not_serve_a_pack_file_that_links_outside_the_pack_folder(refs_dir, tmp_path):
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"x")
    (refs_dir / "LinkedOut").mkdir(parents=True)
    (refs_dir / "LinkedOut" / "01.jpg").symlink_to(outside)

    assert reels.ref_path("LinkedOut", "01.jpg") is None
