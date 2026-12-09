"""Shared helpers for the look-sheet / reference-pack / picture-build tests (conftest.py stays untouched)."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from reels_kg.wmv import config, store
from reels_kg.wmv.db import WMVDB
from reels_kg.wmv.gemini import GeminiResult, Usage
from reels_kg.wmv.mock_providers import MOCK_LOOK, mock_carousel_spec

CODE = "POSTLOOK1"


@pytest.fixture
def refs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Reference packs live under a temp dir, never the repo's ./reel-refs."""
    folder = tmp_path / "reel-refs"
    folder.mkdir()
    monkeypatch.setattr(config, "WMV_REEL_REFS_DIR", folder)
    return folder


def make_pack(refs: Path, shortcode: str = CODE, count: int = 3) -> list[Path]:
    folder = refs / shortcode
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for n in range(1, count + 1):
        path = folder / f"{n:02d}.jpg"
        path.write_bytes(b"\xff\xd8\xff\xe0" + f"slide {n}".encode())
        paths.append(path)
    return paths


class RecordingGemini:
    """Answers every call with `answer`, and remembers how each call was made (which method, prompt, parts, label)."""

    def __init__(self, answer: dict | str | Exception | None = None, by_label: dict | None = None) -> None:
        self.answer = copy.deepcopy(MOCK_LOOK) if answer is None else answer
        self.by_label = by_label or {}  # label -> the answer for that label only
        self.calls: list[dict] = []

    def _reply(self, label: str = "") -> GeminiResult:
        answer = self.by_label.get(label, self.answer)
        if isinstance(answer, Exception):
            raise answer
        text = answer if isinstance(answer, str) else json.dumps(answer)
        return GeminiResult(text=text, usage=Usage("rec-model", 10, 10))

    def multimodal_json(self, parts, schema, label, temperature=0.2, max_output_tokens=16_384):
        self.calls.append({"method": "multimodal", "parts": list(parts), "label": label, "schema": schema,
                           "prompt": "\n".join(p for p in parts if isinstance(p, str))})
        return self._reply(label)

    def text_json(self, prompt, schema, label, temperature=0.7, max_output_tokens=8192, system=None):
        self.calls.append({"method": "text", "parts": [prompt], "label": label, "schema": schema, "prompt": prompt})
        return self._reply(label)


def add_reel(db: WMVDB, shortcode: str = CODE, post_type: str = "carousel", **extra) -> int:
    """An analysed reel/post node."""
    meta = {"url": f"https://www.instagram.com/p/{shortcode}/", "shortcode": shortcode, "post_type": post_type,
            "summary": "Then and now in the city", "hook_text": "Then vs now", **extra}
    return db.upsert_node("reel", f"{shortcode} ({shortcode})", body="", status="active", meta=meta)


def open_db(path: Path) -> WMVDB:
    database = WMVDB(path)
    store.ensure_schema(database)
    return database


IDEA_ANSWER = {"title": "Dubai then and now", "pitch": "Two skylines, one night out.", "pillar": "Paradox of Choice", "emotion": "Relief",
               "format": "picture grid", "storyline": "myth-bust", "persona": "The planner", "angle": "A10",
               "hooks": [{"type": "question", "line": "Who actually picks tonight?", "sub": ""},
                         {"type": "behaviour", "line": "You said idk three times already.", "sub": ""},
                         {"type": "in medias res", "line": "Typing dots, then nothing.", "sub": ""}]}


def add_analysed_post(db: WMVDB, shortcode: str = CODE, post_type: str = "carousel") -> int:
    """A post node the idea writer accepts (from_brain + a summary)."""
    return add_reel(db, shortcode, post_type, from_brain=True, image_count=3,
                    analysis=[{"name": "carousel_structure", "text": "Slide 1 cover, slide 2 a four-panel grid."}])


SID = "i10-then-and-now"
BRIEF_OLD = "An old Dubai street at dusk, wide shot, painted poster art style, small people in neutral clothes"
BRIEF_NEW = "A new Dubai skyline at night, wide shot, painted poster art style, small people in neutral clothes walking"


def picture_spec(**changes) -> dict:
    """A picture-led matched spec that passes the validator: cover, two picture slides, close; two generated pictures."""
    def items(*keys):
        return [{"image": f"match/{SID}/img/{k}.jpg", "label": f"Look {k}"} for k in keys]

    spec = mock_carousel_spec(SID, "dubai")
    spec["slides"] = [
        {"layout": "cover", "visual": {"kind": "type"}, "panels": {"grid": "split-2", "items": items("old", "new")}},
        {"layout": "type", "headline": "Dubai then", "body": "A quiet street.", "panels": {"grid": "full", "items": items("old")}},
        {"layout": "type", "headline": "Dubai now", "panels": {"grid": "grid-4", "items": items("old", "new", "old", "new")}},
        {"layout": "close", "payoff": "Pick one and go.", "ask": {"type": "send", "text": "Send this to a friend."},
         "panels": {"grid": "full", "items": items("new")}}]
    spec["alt"] = ["a", "b", "c", "d"]
    spec["match"] = {"ref": CODE, "carried_by": "pictures", "pictures": {"old": BRIEF_OLD, "new": BRIEF_NEW}}
    spec.update(changes)
    return spec
