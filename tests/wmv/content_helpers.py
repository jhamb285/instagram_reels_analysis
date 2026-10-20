"""Shared fixtures/fakes for the P2/P3 tests (imported by test modules; conftest.py stays untouched)."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from reels_kg.wmv import config, store
from reels_kg.wmv.db import WMVDB
from reels_kg.wmv.gemini import GeminiResult, Usage

FIXTURES = Path(config.FIXTURES_DIR)
KASHIFY_FIXTURES = Path("~/Desktop/clients_ai/kashify/Kashify-/lib/instagram/__fixtures__").expanduser()
VO_SCRIPTS = Path(config.HYPERFRAMES_ROOT) / "videos/_series/vo-scripts.json"


def raw_blueprint() -> dict:
    return json.loads((FIXTURES / "blueprint_raw.json").read_text())


def clean_script() -> dict:
    return json.loads((FIXTURES / "script.json").read_text())


def script_with(**changes) -> dict:
    data = copy.deepcopy(clean_script())
    data.update(changes)
    return data


class FakeGemini:
    """Scripted Gemini: pops responses in order (a str, a dict → JSON, or an Exception to raise)."""

    def __init__(self, text_responses=None, media_responses=None, style_responses=None, usage=(1000, 500)):
        self.text_responses = list(text_responses or [])
        self.style_responses = list(style_responses or [])
        self.media_responses = list(media_responses or [])
        self.prompts: list[str] = []
        self.labels: list[str] = []
        self.usage = usage

    def _next(self, queue):
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        text = item if isinstance(item, str) else json.dumps(item)
        return GeminiResult(text=text, usage=Usage("fake-model", *self.usage))

    def multimodal_json(self, parts, schema, label, temperature=0.2, max_output_tokens=16_384):
        self.labels.append(label)
        self.prompts.append(next((p for p in parts if isinstance(p, str)), ""))
        return self._next(self.media_responses)

    def text_json(self, prompt, schema, label, temperature=0.7, max_output_tokens=8192, system=None):
        self.labels.append(label)
        self.prompts.append(prompt)
        if label == "wmv_style":
            if self.style_responses:
                return self._next(self.style_responses)
            return GeminiResult(text=json.dumps({"style_id": "voxA", "reason": "fake", "scene_plan": []}),
                                usage=Usage("fake-model", 10, 10))
        return self._next(self.text_responses)


@pytest.fixture
def cdb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WMVDB:
    """A migrated content DB with media in tmp and a generous cap."""
    monkeypatch.setattr(config, "WMV_MEDIA_DIR", tmp_path / "media")
    monkeypatch.setattr(config, "WMV_DAILY_USD_CAP", 3.0)
    database = WMVDB(tmp_path / "content.sqlite")
    store.ensure_schema(database)
    yield database
    database.close()


@pytest.fixture
def mock_providers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(config, "WMV_MOCK_PROVIDERS", True)
    monkeypatch.setattr(config, "WMV_MEDIA_DIR", tmp_path / "media")
    yield config
