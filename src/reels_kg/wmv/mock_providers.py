"""Fixture providers for WMV_MOCK_PROVIDERS=1 (local smoke tests, no Gemini/Apify/yt-dlp calls).

Like Kashify's VIRAL_MOCK_PROVIDER: the whole pipeline runs end to end against JSON fixtures in
wmv/fixtures/. Never enable on the server.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import config
from .blueprint import DownloadedMedia
from .gemini import GeminiResult, Part, Usage
from .profile import NormalizedMedia, RunHandle, normalize_apify_post


def _fixture(name: str) -> str:
    return (Path(config.FIXTURES_DIR) / name).read_text(encoding="utf-8")


def mock_carousel_spec(cid: str, city: str) -> dict:
    """A small spec that passes carousel_spec.validate (for mock mode and tests)."""
    def body(headline: str, layout: str = "type", loop: str | None = "Keep swiping") -> dict:
        slide = {"layout": layout, "headline": headline, "body": "One plain sentence that earns the swipe."}
        return {**slide, "loop": loop} if loop else slide

    slides = [{"layout": "cover", "visual": {"kind": "type"}},
              {"layout": "stake", "headline": "Your group chat has a problem", "body": "Everyone waits for someone else to pick.", "loop": "Here is the pattern"},
              body("Nobody suggests a place"), body("Everyone says idk"),
              {"layout": "poll", "question": "Who picks tonight?", "options": [{"key": "A", "text": "Me"}, {"key": "B", "text": "Not me"}]},
              {"layout": "recap", "headline": "The idk cycle", "items": [{"title": "Someone asks", "meta": "9 pm"}, {"title": "Everyone shrugs"}, {"title": "You stay in"}]},
              {"layout": "close", "payoff": "Pick one and go.", "ask": {"type": "send", "text": "Send this to the friend who always says idk."}}]
    return {"id": cid, "series": cid[0].upper(), "city": city, "title": "The idk cycle", "angle": "A10",
            "pillar": "Paradox of Choice", "persona": None, "shape": "send-this", "mechanic": "send",
            "styles": ["type-led", "chat"], "date_bound": False,
            "hooks": [{"id": "a", "type": "question", "cover": "Who actually picks tonight?", "sub": "Not you."},
                      {"id": "b", "type": "guess-reveal", "cover": "Guess how long the chat takes.", "sub": "Longer than the night."},
                      {"id": "c", "type": "phone-moment", "cover": "\"idk, you pick\"", "sub": None}],
            "slides": slides, "caption": "Who picks tonight?\n\nNobody does.\nSend this to the friend who always says idk.",
            "hashtags": ["dubainightlife", "dubaiweekend", "groupchat"], "alt": [f"slide {i}" for i in range(1, 8)],
            "facts_used": [], "media": []}


def _mock_text(prompt: str, label: str) -> str | None:
    """Answers for the idea jobs and the carousel writer in mock mode; None for labels this does not handle."""
    if label == "wmv_carousel":
        found = re.search(r'"id" MUST be `([^`]+)`.*?"city" MUST be "([a-z]+)"', prompt, re.S)
        return json.dumps(mock_carousel_spec(found.group(1), found.group(2)) if found else {})
    if label in ("wmv_idea_from_ref", "wmv_idea_from_node"):
        return json.dumps({"title": "The group chat that never decides", "pitch": "A chat where nobody picks and the night slips away.",
                           "pillar": "Paradox of Choice", "emotion": "Relief", "format": "chat bubbles", "storyline": "myth-bust",
                           "persona": "The planner who gives up", "angle": "A10",
                           "hooks": [{"type": "question", "line": "Who actually picks tonight?", "sub": ""},
                                     {"type": "behaviour", "line": "You said idk three times already.", "sub": ""},
                                     {"type": "in medias res", "line": "Typing dots, then nothing.", "sub": ""}]})
    if label == "wmv_idea_breakdown":
        return json.dumps({"pillar": "Paradox of Choice", "emotion": "Relief", "format": "chat bubbles",
                           "storyline": "myth-bust", "persona": "The planner who gives up", "angle": "A10"})
    if label == "wmv_hooks_more":
        n = int((re.search(r"Write exactly (\d+)", prompt) or [0, 5])[1])
        return json.dumps({"hooks": [{"type": "question", "line": f"Mock hook number {chr(97 + i)}, who decides?", "sub": ""} for i in range(n)]})
    return None


MOCK_LOOK = {"carried_by": "pictures", "why": "Every slide is a picture grid.", "borrowed_style": "a video game's cover art",
             "picture_style": "Painted poster art beside wide city photos at dusk.", "palette": "amber and magenta",
             "type_feel": "chunky outlined capitals", "aspect": "1:1", "opening_line": "Then vs now",
             "slides": [{"n": 1, "grid": "split-2", "panels": ["old skyline", "new skyline"], "text_on_image": ["Then", "Now"], "job": "cover"},
                        {"n": 2, "grid": "grid-4", "panels": ["poster", "old street", "poster", "new street"], "text_on_image": [], "job": "compare"}]}


class MockGemini:
    """Returns the fixture blueprint for multimodal calls, the fixture script / a style pick for text calls."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def multimodal_json(self, parts: list[Part], schema: dict | None, label: str,
                        temperature: float = 0.2, max_output_tokens: int = 16_384) -> GeminiResult:
        self.calls.append(label)
        prompt = "\n\n".join(p for p in parts if isinstance(p, str))
        if label == "wmv_look":
            return GeminiResult(text=json.dumps(MOCK_LOOK), usage=Usage(model="mock-gemini"))
        mocked = _mock_text(prompt, label)  # an idea or carousel prompt that was sent with the reference's pictures
        if mocked is not None:
            return GeminiResult(text=mocked, usage=Usage(model="mock-gemini"))
        return GeminiResult(text=_fixture("blueprint_raw.json"), usage=Usage(model="mock-gemini"))

    def text_json(self, prompt: str, schema: dict | None, label: str, temperature: float = 0.7,
                  max_output_tokens: int = 8192, system: str | None = None) -> GeminiResult:
        self.calls.append(label)
        mocked = _mock_text(prompt, label)
        if mocked is not None:
            return GeminiResult(text=mocked, usage=Usage(model="mock-gemini"))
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
