"""Fixture providers for WMV_MOCK_PROVIDERS=1 (local smoke tests, no Gemini/Apify/yt-dlp calls).

Like Kashify's VIRAL_MOCK_PROVIDER: the whole pipeline runs end to end against JSON fixtures in
wmv/fixtures/. Never enable on the server.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import config
from .blueprint import DownloadedMedia
from .gemini import GeminiResult, Part, Usage
from .profile import NormalizedMedia, RunHandle, normalize_apify_post


def _fixture(name: str) -> str:
    return (Path(config.FIXTURES_DIR) / name).read_text(encoding="utf-8")


class MockGemini:
    """Returns the fixture blueprint for multimodal calls, the fixture script / a style pick for text calls."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def multimodal_json(self, parts: list[Part], schema: dict | None, label: str,
                        temperature: float = 0.2, max_output_tokens: int = 16_384) -> GeminiResult:
        self.calls.append(label)
        return GeminiResult(text=_fixture("blueprint_raw.json"), usage=Usage(model="mock-gemini"))

    def text_json(self, prompt: str, schema: dict | None, label: str, temperature: float = 0.7,
                  max_output_tokens: int = 8192, system: str | None = None) -> GeminiResult:
        self.calls.append(label)
        if label == "wmv_style":
            text = json.dumps({"style_id": "voxA", "reason": "mock: Vox evidence desk suits a guess-and-reveal explainer",
                               "scene_plan": []})
        else:
            text = _fixture("script.json")
        return GeminiResult(text=text, usage=Usage(model="mock-gemini"))


class MockDownloader:
    def fetch(self, url: str, shortcode: str, out_dir: Path) -> DownloadedMedia:
        return DownloadedMedia(path=None, thumbnail=None, meta={
            "uploader_id": "mock_creator", "uploader": "Mock Creator", "duration": 31.5, "view_count": 120000,
            "like_count": 8000, "comment_count": 140,
            "description": "Guess how many pasta shapes you own #pasta #cookinghacks"})


class MockInstagramProvider:
    def fetch_profile(self, username: str) -> tuple[dict, int]:
        return {"username": username, "full_name": "Mock Creator", "followers": 50000, "posts": 13}, 1

    def start_posts_run(self, username: str, max_items: int) -> RunHandle:
        return RunHandle(run_id="mock-run", dataset_id="mock-dataset", status="SUCCEEDED")

    def get_run(self, run_id: str, wait_seconds: int = 0) -> RunHandle:
        return RunHandle(run_id=run_id, dataset_id="mock-dataset", status="SUCCEEDED")

    def abort_run(self, run_id: str) -> None:
        return None

    def list_run_items(self, dataset_id: str, offset: int, limit: int) -> tuple[list[NormalizedMedia], int]:
        items = json.loads(_fixture("profile_posts.json"))[offset:offset + limit]
        return [m for m in (normalize_apify_post(i) for i in items) if m], len(items)
