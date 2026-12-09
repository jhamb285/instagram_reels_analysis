"""Use groups on the Reels page: what each saved reel is for (AI skills, reel structure, marketing...).

Reels reviewed by hand are listed in reel_uses.json. Reels added later fall back to keyword rules over their
analysed text until they are reviewed; a reel no rule recognises is shown under "To sort".
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

UNSORTED = "unsorted"
UNSORTED_LABEL = "To sort"
USES_PATH = Path(__file__).with_name("reel_uses.json")

# First match wins, so the narrow WMV and craft groups run before the broad AI ones.
_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (group, re.compile(pattern)) for group, pattern in (
        ("wmv_ideas", r"nightlife|nightclub|\brave\b|event (?:discovery|promotion|marketing)|going out"
                      r"|offline social|experience economy|irl\b|doomscroll|digital detox"),
        ("visual_style", r"motion design|animation style|video editing|editing (?:workflow|strategy)|talking head"
                         r"|cinematic|moodboard|background sound|visual effect|typography"),
        ("reel_structure", r"\bhooks?\b.*(?:framework|formula|template|that always)|viral (?:reel|hook|carousel|content)"
                           r"|retention|storytelling|carousel format|content strategy|short-form content"),
        ("marketing", r"ad formats?|ad creative|paid social|\bugc\b|psychology|brand positioning|brand strategy"
                      r"|marketing strategy|distribution|personal brand|\bsales\b"),
        ("ai_skills", r"claude|\bmcp\b|\bllms?\b|ai agents?|github repo|open source|token usage|knowledge base"
                      r"|second brain|prompt"),
        ("startup_ai", r"startup|founder|\bmvp\b|venture|valuation|\bipo\b|ai industry|ai strategy|side hustle"),
    )
)


class Placement(NamedTuple):
    group: str
    also: tuple[str, ...]
    reviewed: bool


@lru_cache(maxsize=1)
def _uses() -> tuple[dict[str, str], dict[str, Placement]]:
    data = json.loads(USES_PATH.read_text(encoding="utf-8"))["categories"]
    labels = {key: value["label"] for key, value in data.items()}
    placements = {reel["shortcode"]: Placement(key, tuple(reel.get("also") or ()), True)
                  for key, value in data.items() for reel in value["reels"]}
    return labels, placements


def labels() -> dict[str, str]:
    """Group key → display label, in page order, with the catch-all last."""
    return {**_uses()[0], UNSORTED: UNSORTED_LABEL}


def place(shortcode: str | None, text: str) -> Placement:
    """Where a reel belongs: its reviewed group, else the first keyword rule matching its lowercased text."""
    reviewed = _uses()[1].get(shortcode or "")
    if reviewed:
        return reviewed
    for group, pattern in _RULES:
        if pattern.search(text):
            return Placement(group, (), False)
    return Placement(UNSORTED, (), False)
