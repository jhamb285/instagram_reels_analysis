"""The Instagram caption for a video made from an idea, built from its reel script's draft.

The draft's `caption` carries {{city}} (and possibly other {{count}} tokens that the video build fills from live
data). Only {{city}} is known here: any sentence that still holds another token is dropped, so raw braces and
invented numbers never reach Instagram. The draft's hashtags are written for the script's own city; for an
output made for the other city, tags that contain the script's city name get the output's city name instead.
"""
from __future__ import annotations

import re

CITY_NAMES = {"dubai": "Dubai", "bangalore": "Bangalore"}
_TOKEN = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def city_name(city: str) -> str:
    key = (city or "").strip().lower()
    return CITY_NAMES.get(key, key.title())


def fill_caption_text(text: str, city: str) -> str:
    """Fill {{city}}; drop every sentence that still has an unfilled {{token}}."""
    name = city_name(city) if city else ""
    lines = []
    for line in str(text or "").replace("\r", "").split("\n"):
        kept = []
        for sentence in _SENTENCE_END.split(line):
            if name:
                sentence = re.sub(r"\{\{\s*city\s*\}\}", name, sentence)
            if "{{" in sentence or "}}" in sentence:
                continue
            kept.append(sentence)
        lines.append(" ".join(kept).strip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def swap_city_tags(tags: list[str], script_city: str, output_city: str) -> list[str]:
    """Replace the script's city name inside tags that contain it; every other tag stays as written."""
    old, new = (script_city or "").strip().lower(), (output_city or "").strip().lower()
    clean = [str(t).strip().lstrip("#").replace(" ", "") for t in tags or [] if str(t).strip().lstrip("#")]
    if not old or not new or old == new:
        return clean
    return [re.sub(re.escape(old), new, t, flags=re.I) if old in t.lower() else t for t in clean]


def build_caption(draft: dict, output_city: str = "", script_city: str = "") -> str:
    """Caption text, a blank line, then `#tag` words. "" when the draft has no usable caption."""
    draft = draft or {}
    own = (script_city or str(draft.get("city") or "")).strip().lower()
    city = (output_city or "").strip().lower() or own
    text = fill_caption_text(str(draft.get("caption") or ""), city)
    if not text:
        return ""
    tags = swap_city_tags(draft.get("hashtags") or [], own, city)
    return (text + ("\n\n" + " ".join("#" + t for t in tags) if tags else "")).strip()
