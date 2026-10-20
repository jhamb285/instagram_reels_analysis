"""Blueprint port: timestamps, schema, prompt, normalizer, MP4 duration, URL handling and the mocked job."""
from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from reels_kg.wmv import blueprint as bp
from reels_kg.wmv import config, store
from reels_kg.wmv.blueprint import BlueprintParseError, MediaError

from .content_helpers import FakeGemini, cdb, raw_blueprint  # noqa: F401  (fixture)


# ── timestamps.ts ──

@pytest.mark.parametrize("value,expected", [
    ("0:05.2", 5.2), ("1:04", 64.0), ("01:04.5", 64.5), ("0:01:04", 64.0), ("64", 64.0), (12.5, 12.5),
    ("", None), ("abc", None), ("0:75", None), (-1, None), (None, None), (True, None),
])
def test_parse_timecode(value, expected):
    assert bp.parse_timecode(value, None) == expected


def test_minute_encoded_numbers_are_decoded_past_duration():
    assert bp.parse_timecode(100.2, 70) == 60.2
    assert bp.parse_timecode(118, 130) == 118  # within the known duration → real seconds


def test_minute_encoding_rejects_seconds_part_over_60():
    assert not bp.looks_like_minute_encoded(175, None)


def test_repair_timestamp_clamps_and_handles_bad_values():
    assert bp.repair_timestamp(None, None, 30) == 0.0
    assert bp.repair_timestamp(45, 40, 30) == 30


def test_repair_reported_duration_bounds():
    assert bp.repair_reported_duration(0) is None and bp.repair_reported_duration(31.5) == 31.5
    assert bp.repair_reported_duration(10 ** 6) is None


def test_enforce_monotonic_snaps_backwards_starts():
    out = bp.enforce_monotonic([{"start": 0, "end": 5}, {"start": 2, "end": 1}])
    assert out[1] == {"start": 5, "end": 5}


# ── schema + prompt ──

def test_reel_schema_requires_transcript_and_duration():
    schema = bp.build_blueprint_schema("reel")
    assert {"duration", "transcript", "transferablePattern"} <= set(schema["required"])


def test_image_schema_has_no_transcript():
    schema = bp.build_blueprint_schema("image")
    assert "transcript" not in schema["properties"] and "duration" not in schema["required"]


def test_schema_is_accepted_by_google_genai_types():
    from google.genai import types

    assert types.Schema.model_validate(bp.build_blueprint_schema("reel")).type is not None


def test_reel_prompt_mentions_platform_window_and_rules():
    prompt = bp.build_reel_prompt(bp.PromptContext(platform="tiktok", duration_seconds=75, caption="hi",
                                                   hashtags=["a"], views=10))
    assert "TikTok video" in prompt and "(75s)" in prompt and "1:15" in prompt and "Public metrics" in prompt
    assert "transferablePattern must be topic-agnostic" in prompt and "Kashify" not in prompt


def test_reel_prompt_truncated_window():
    prompt = bp.build_reel_prompt(bp.PromptContext(duration_seconds=700, analyze_seconds=600, truncated=True))
    assert "Only the first 600 seconds" in prompt


def test_reel_prompt_unknown_duration():
    assert "Report its exact length" in bp.build_reel_prompt(bp.PromptContext())


def test_image_prompt():
    assert "single image post" in bp.build_image_prompt(bp.PromptContext(format="image"))


# ── normalizer (parse-blueprint.ts) ──

def test_normalize_fixture_blueprint():
    result = bp.normalize_blueprint(raw_blueprint(), duration_seconds=31.5, analyzed_seconds=31.5)
    assert result.hook.type == "question" and len(result.beats) == 6
    assert result.beats[1].startSeconds == 2.8 and result.transcript.segments[-1].end == 31.5
    assert result.hashtags.examples == ["pasta", "cookinghacks", "dinner"]
    assert result.transferablePattern.structureTemplate[0] == "Guess question about a count"


def test_normalize_uses_reported_duration_when_unknown():
    assert bp.normalize_blueprint(raw_blueprint()).durationSeconds == 31.5


def test_normalize_drops_segments_outside_window():
    result = bp.normalize_blueprint(raw_blueprint(), duration_seconds=31.5, analyzed_seconds=10, truncated=True)
    assert all(s.start < 10 for s in result.transcript.segments) and result.truncated


def test_normalize_coerces_bad_enums_and_fills_defaults():
    raw = {"hook": {"verbatim": "Hi", "type": "weird"}, "beats": [{"start": "0:01", "end": "0:00"}],
           "audio": {"type": "laser"}, "textOverlay": {"position": "left"}, "language": {"spoken": "en-US"}}
    result = bp.normalize_blueprint(raw, duration_seconds=20)
    assert result.hook.type == "other" and result.audio.type == "mixed" and result.textOverlay.position == "none"
    assert result.beats[0].label == "Beat 1" and result.beats[0].endSeconds >= result.beats[0].startSeconds
    assert result.language.isEnglish is True


def test_normalize_carousel_slides_sorted_and_reindexed():
    raw = {"hook": {"verbatim": "x"}, "slides": [{"index": 3, "role": "cta"}, {"index": 1, "role": "cover_hook"}]}
    result = bp.normalize_blueprint(raw, fmt="carousel")
    assert [s.role for s in result.slides] == ["cover_hook", "cta"] and result.transcript is None


def test_normalize_empty_payload_raises():
    with pytest.raises(BlueprintParseError, match="Empty"):
        bp.normalize_blueprint({})


def test_normalize_unusable_payload_raises():
    with pytest.raises(BlueprintParseError, match="no usable content"):
        bp.normalize_blueprint({"language": {"isEnglish": True}})


def test_parse_response_accepts_fenced_json():
    text = "```json\n" + json.dumps(raw_blueprint()) + "\n```"
    assert bp.parse_blueprint_response(text, fmt="reel").hook.verbatim.startswith("Guess")


def test_parse_response_rejects_non_json():
    with pytest.raises(BlueprintParseError):
        bp.parse_blueprint_response("no json here")


# ── mp4-duration.ts ──

def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def test_mp4_duration_from_mvhd_v0():
    mvhd = _box(b"mvhd", bytes(4) + bytes(8) + struct.pack(">II", 1000, 31500) + bytes(80))
    data = _box(b"ftyp", b"isom") + _box(b"moov", mvhd)
    assert bp.read_mp4_duration_seconds(data) == 31.5


def test_mp4_duration_from_mvhd_v1():
    payload = bytes([1, 0, 0, 0]) + bytes(16) + struct.pack(">IQ", 600, 600 * 42) + bytes(80)
    assert bp.read_mp4_duration_seconds(_box(b"moov", _box(b"mvhd", payload))) == 42


def test_mp4_duration_from_sidx():
    refs = struct.pack(">III", 0, 90000 * 10, 0) * 2
    payload = bytes(4) + struct.pack(">II", 1, 90000) + struct.pack(">II", 0, 0) + struct.pack(">HH", 0, 2) + refs
    assert bp.read_mp4_duration_seconds(_box(b"sidx", payload)) == 20


def test_mp4_duration_none_for_garbage():
    assert bp.read_mp4_duration_seconds(b"not an mp4 at all") is None


# ── URLs (reels_kg.download, TikTok added additively) ──

@pytest.mark.parametrize("url,platform,short", [
    ("https://www.instagram.com/reel/ABC123/?igsh=x", "instagram", "ABC123"),
    ("https://www.tiktok.com/@someone/video/7312345678901234567?lang=en", "tiktok", "tt_7312345678901234567"),
    ("https://vm.tiktok.com/ZMabc123/", "tiktok", "tt_ZMabc123"),
    ("https://x.com/someone/status/1790000000000000000", "x", "tw_1790000000000000000"),
])
def test_canonical_url(url, platform, short):
    got_platform, normalized, shortcode = bp.canonical_url(url)
    assert (got_platform, shortcode) == (platform, short) and "?" not in normalized.replace("?lang", "")


def test_tiktok_url_normalized_without_query():
    assert bp.canonical_url("https://www.tiktok.com/@a/video/123?x=1")[1] == "https://www.tiktok.com/@a/video/123"


def test_instagram_carousel_is_rejected():
    with pytest.raises(MediaError) as e:
        bp.canonical_url("https://www.instagram.com/p/ABC123/")
    assert e.value.code == "unsupported_media"


@pytest.mark.parametrize("url", ["https://youtube.com/watch?v=1", "https://www.tiktok.com/@someone"])
def test_unsupported_urls(url):
    with pytest.raises(MediaError):
        bp.canonical_url(url)


def test_download_module_still_handles_instagram_and_tweets():
    from reels_kg.download import detect_post_type, extract_shortcode, normalize_url

    assert extract_shortcode("https://www.instagram.com/reel/XYZ/") == "XYZ"
    assert normalize_url("https://twitter.com/a/status/12") == "https://x.com/a/status/12"
    assert detect_post_type("https://www.tiktok.com/@a/video/1") == "reel"


# ── yt-dlp downloader (subprocess mocked) ──

def test_ytdlp_downloader_rejects_declared_oversize(monkeypatch, tmp_path):
    monkeypatch.setattr(bp, "_yt_dlp_metadata", lambda url: {"filesize": config.WMV_MEDIA_MAX_BYTES + 1})
    with pytest.raises(MediaError) as e:
        bp.YtDlpDownloader().fetch("https://www.instagram.com/reel/A/", "A", tmp_path)
    assert e.value.code == "media_too_large"


def test_ytdlp_downloader_rejects_actual_oversize(monkeypatch, tmp_path):
    video = tmp_path / "A.mp4"
    video.write_bytes(b"x" * 64)
    monkeypatch.setattr(bp, "_yt_dlp_metadata", lambda url: {})
    monkeypatch.setattr("reels_kg.download.download_reel", lambda url, out: (str(video), "h"))
    monkeypatch.setattr(config, "WMV_MEDIA_MAX_BYTES", 10)
    with pytest.raises(MediaError):
        bp.YtDlpDownloader().fetch("https://www.instagram.com/reel/A/", "A", tmp_path)
    assert not video.exists()


def test_ytdlp_downloader_success_makes_thumbnail(monkeypatch, tmp_path):
    video = tmp_path / "A.mp4"
    video.write_bytes(b"x" * 64)
    monkeypatch.setattr(bp, "_yt_dlp_metadata", lambda url: {"uploader_id": "u"})
    monkeypatch.setattr("reels_kg.download.download_reel", lambda url, out: (str(video), "h"))
    monkeypatch.setattr(bp, "make_thumbnail", lambda v, out: out)
    media = bp.YtDlpDownloader().fetch("https://www.instagram.com/reel/A/", "A", tmp_path)
    assert media.path == video and media.thumbnail.name == "A.jpg" and media.meta == {"uploader_id": "u"}


def test_ytdlp_downloader_maps_download_failure(monkeypatch, tmp_path):
    import subprocess

    def boom(url, out):
        raise subprocess.CalledProcessError(1, "yt-dlp", stderr="private video")

    monkeypatch.setattr(bp, "_yt_dlp_metadata", lambda url: {})
    monkeypatch.setattr("reels_kg.download.download_reel", boom)
    with pytest.raises(MediaError) as e:
        bp.YtDlpDownloader().fetch("https://www.instagram.com/reel/A/", "A", tmp_path)
    assert e.value.code == "media_unavailable"


def test_make_thumbnail_without_ffmpeg(monkeypatch, tmp_path):
    monkeypatch.setattr(bp.shutil, "which", lambda name: None)
    assert bp.make_thumbnail(tmp_path / "v.mp4", tmp_path / "t.jpg") is None


def test_yt_dlp_metadata_parses_first_json_line(monkeypatch):
    class Proc:
        returncode, stdout = 0, '{"duration": 12}\n'

    monkeypatch.setattr(bp.subprocess, "run", lambda *a, **k: Proc())
    assert bp._yt_dlp_metadata("u") == {"duration": 12}


# ── the job, with mocked download + Gemini ──

class FileDownloader:
    def __init__(self, tmp: Path, meta: dict | None = None):
        self.path = tmp / "clip.mp4"
        self.meta = meta if meta is not None else {"uploader_id": "pastaqueen", "uploader": "Pasta Queen",
                                                   "duration": 31.5, "view_count": 900000, "like_count": 1,
                                                   "description": "Guess how many #pasta"}

    def fetch(self, url, shortcode, out_dir):
        self.path.write_bytes(b"\x00" * 128)
        return bp.DownloadedMedia(path=self.path, meta=self.meta)


def _ref(db, url="https://www.instagram.com/reel/ABC123/"):
    return store.upsert_ref(db, url, "instagram", meta={"shortcode": "ABC123"})


def test_run_blueprint_stores_blueprint_structure_node_and_deletes_media(cdb, tmp_path):
    ref_id = _ref(cdb)
    dl = FileDownloader(tmp_path)
    gemini = FakeGemini(media_responses=[raw_blueprint()])
    outcome = bp.run_blueprint(cdb, ref_id, gemini=gemini, downloader=dl)
    ref = store.get_ref(cdb, ref_id)
    assert ref["status"] == "blueprinted" and ref["creator"] == "pastaqueen" and ref["views"] == 900000
    assert ref["blueprint"]["transcript"]["full"].startswith("Guess how many pasta")
    structure = cdb.get_node(outcome.structure_node_id)
    assert structure["type"] == "structure" and "(ref 1)" in structure["title"]
    assert "[audience]" in json.loads(structure["meta_json"])["placeholders"]
    edge = cdb.conn.execute("SELECT * FROM edges WHERE src=? AND dst=?", (outcome.structure_node_id, outcome.reel_node_id)).fetchone()
    assert edge["type"] == "derived_from"
    assert not dl.path.exists() and outcome.cost_usd > 0
    assert "TikTok" not in gemini.prompts[0] and "Instagram Reel" in gemini.prompts[0]


def test_run_blueprint_reuses_existing_reel_node(cdb, tmp_path):
    ref_id = _ref(cdb)
    existing = cdb.upsert_node("reel", "Old reel (ABC123)", meta={"url": "https://www.instagram.com/reel/ABC123/"})
    outcome = bp.run_blueprint(cdb, ref_id, gemini=FakeGemini(media_responses=[raw_blueprint()]),
                               downloader=FileDownloader(tmp_path))
    assert outcome.reel_node_id == existing


def test_run_blueprint_retries_once_on_unparseable_output(cdb, tmp_path):
    ref_id = _ref(cdb)
    gemini = FakeGemini(media_responses=["not json", raw_blueprint()])
    bp.run_blueprint(cdb, ref_id, gemini=gemini, downloader=FileDownloader(tmp_path))
    assert gemini.labels == ["wmv_deconstruct", "wmv_deconstruct"]


def test_run_blueprint_fails_after_two_bad_outputs(cdb, tmp_path):
    ref_id = _ref(cdb)
    dl = FileDownloader(tmp_path)
    with pytest.raises(MediaError) as e:
        bp.run_blueprint(cdb, ref_id, gemini=FakeGemini(media_responses=["{}", "nope"]), downloader=dl)
    assert e.value.code == "ai_failed" and e.value.cost_usd > 0
    ref = store.get_ref(cdb, ref_id)
    assert ref["status"] == "failed" and "ai_failed" in ref["error_message"] and not dl.path.exists()


def test_run_blueprint_warns_on_long_and_non_english(cdb, tmp_path):
    raw = raw_blueprint()
    raw["language"] = {"spoken": "Arabic", "onScreen": "Arabic", "isEnglish": False}
    ref_id = _ref(cdb)
    dl = FileDownloader(tmp_path, meta={"duration": 120})
    outcome = bp.run_blueprint(cdb, ref_id, gemini=FakeGemini(media_responses=[raw]), downloader=dl)
    assert "long_reel" in outcome.warnings and "non_english_source" in outcome.warnings


def test_run_blueprint_truncates_over_ten_minutes(cdb, tmp_path):
    ref_id = _ref(cdb)
    outcome = bp.run_blueprint(cdb, ref_id, gemini=FakeGemini(media_responses=[raw_blueprint()]),
                               downloader=FileDownloader(tmp_path, meta={"duration": 700}))
    assert "truncated_to_600s" in outcome.warnings


def test_run_blueprint_unknown_ref():
    from reels_kg.wmv.db import WMVDB

    db = WMVDB(":memory:")
    with pytest.raises(MediaError):
        bp.run_blueprint(db, 99, gemini=FakeGemini(), downloader=None)


def test_run_blueprint_with_mock_providers(cdb, monkeypatch):
    monkeypatch.setattr(config, "WMV_MOCK_PROVIDERS", True)
    ref_id = _ref(cdb)
    outcome = bp.run_blueprint(cdb, ref_id)
    assert outcome.model == "mock-gemini" and store.get_ref(cdb, ref_id)["creator"] == "mock_creator"


def test_get_downloader_defaults_to_ytdlp(monkeypatch):
    monkeypatch.setattr(config, "WMV_MOCK_PROVIDERS", False)
    assert isinstance(bp.get_downloader(), bp.YtDlpDownloader)


def test_kashify_fixture_shapes_feed_the_normalizer():
    """A Kashify-style blueprint with numeric seconds (older outputs) still normalizes."""
    raw = {"hook": {"verbatim": "Stop doing this", "type": "contrarian", "whyItWorks": "w"},
           "beats": [{"startSeconds": 0, "endSeconds": 3, "label": "Hook", "purpose": "p"}],
           "transferablePattern": {"summary": "s", "structureTemplate": ["a"]}}
    assert bp.normalize_blueprint(raw, duration_seconds=30).beats[0].endSeconds == 3
