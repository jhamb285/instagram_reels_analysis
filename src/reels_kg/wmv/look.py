"""The look sheet: what a saved reference post or reel LOOKS like, written by a model that is shown its pictures.

Why this exists: an idea made from a reference used to be written from the text analysis alone, so a post whose
selling point was its pictures (a meme grid, generated art, a borrowed game or film style) came out as house-style
text slides. Now the reference's slides (or eight frames of a reel) travel as a reference pack (reels.ref_files) and
one multimodal call per reference writes this sheet: the layout of every slide, the picture style, the palette, the
style it borrows, and `carried_by`: whether the pictures, the design, the data or the words are what sells it.

The idea writer, the carousel writer and the Mac builder all read the sheet, and the first two are also shown the
pictures themselves (`ask`). A reference with no pack on this machine simply has no sheet; callers carry on with text.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

from . import reels
from .db import WMVDB
from .gemini import GeminiLike, GeminiResult, MediaPart, get_gemini, parse_json_object

log = logging.getLogger("wmv.look")

CARRIED_BY = ("pictures", "design", "data", "words")
GRIDS = ("split-2", "grid-4", "full", "other")
MAX_PICTURES = 10  # pictures shown to a model in one call
LABEL = "wmv_look"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS reel_looks (
    shortcode  TEXT PRIMARY KEY,
    look_json  TEXT NOT NULL,
    model      TEXT,
    pictures   INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
"""


def ensure_schema(db: WMVDB) -> None:
    db.conn.executescript(_SCHEMA)


def get(db: WMVDB, shortcode: str | None) -> dict | None:
    if not shortcode:
        return None
    ensure_schema(db)
    row = db.conn.execute("SELECT look_json FROM reel_looks WHERE shortcode=?", (shortcode,)).fetchone()
    try:
        return json.loads(row["look_json"]) if row else None
    except ValueError:
        return None


def save(db: WMVDB, shortcode: str, look: dict, model: str = "", pictures: int = 0) -> None:
    ensure_schema(db)
    db.conn.execute("INSERT OR REPLACE INTO reel_looks(shortcode, look_json, model, pictures, created_at) VALUES(?,?,?,?,?)",
                    (shortcode, json.dumps(look, ensure_ascii=False), model, pictures, time.time()))
    db.conn.commit()


def forget(db: WMVDB, shortcode: str) -> None:
    """Drop a stored sheet, so the next idea or script writes it again (after the pack changed)."""
    ensure_schema(db)
    db.conn.execute("DELETE FROM reel_looks WHERE shortcode=?", (shortcode,))
    db.conn.commit()


# ── the pictures ──

def media_parts(shortcode: str | None, limit: int = MAX_PICTURES) -> list[MediaPart]:
    """The reference pack as model input, in slide order. A long post keeps its first slides and its last one."""
    files = reels.ref_files(shortcode)
    if len(files) > limit:
        files = [*files[:limit - 1], files[-1]]
    return [MediaPart(mime_type="image/jpeg", path=p, label=f"reference {p.stem}") for p in files]


def ask(gemini: GeminiLike, prompt: str, schema: dict | None, label: str, pictures: list[MediaPart],
        temperature: float = 0.7, max_output_tokens: int = 8192) -> GeminiResult:
    """One call: with the reference's pictures when there are any, as plain text otherwise."""
    if pictures:
        return gemini.multimodal_json([prompt, *pictures], schema, label, temperature=temperature,
                                      max_output_tokens=max_output_tokens)
    return gemini.text_json(prompt, schema, label, temperature=temperature, max_output_tokens=max_output_tokens)


# ── writing the sheet ──

def _s(description: str) -> dict:
    return {"type": "STRING", "description": description}


def schema() -> dict:
    slide = {"type": "OBJECT", "properties": {
        "n": {"type": "INTEGER", "description": "Slide or frame number, from 1"},
        "grid": _s("split-2 (two halves) | grid-4 (four panels) | full (one picture) | other (text, table, chart, screenshot)"),
        "panels": {"type": "ARRAY", "items": _s("What one panel shows, as an art director would brief it")},
        "text_on_image": {"type": "ARRAY", "items": _s("A line of text seen on the slide, as written")},
        "job": _s("What this slide does for the viewer, in a few words")},
        "required": ["n", "grid", "panels"]}
    return {"type": "OBJECT", "properties": {
        "carried_by": _s("pictures | design | data | words: the ONE thing that makes people stop and share it"),
        "why": _s("One sentence: why that is what carries it"),
        "borrowed_style": _s("The existing style it borrows, named concretely (a game's cover art, a film poster, an app "
                             "screen), or an empty string"),
        "picture_style": _s("How its pictures are made and lit, in two sentences, usable as an image brief"),
        "palette": _s("The main colours, in plain words"),
        "type_feel": _s("The lettering: weight, case, where it sits"),
        "aspect": _s("The slide shape, e.g. 1:1, 4:5, 9:16"),
        "opening_line": _s("The words on the first slide or frame, as written"),
        "slides": {"type": "ARRAY", "items": slide}},
        "required": ["carried_by", "picture_style", "slides"]}


def build_prompt(meta: dict, count: int) -> str:
    kind = "post" if (meta.get("post_type") or "reel") != "reel" else "reel"
    shown = (f"its {count} slides in order" if kind == "post" else
             f"{count} frames spread evenly over its {meta.get('duration_seconds') or '?'} seconds")
    return "\n".join([
        f"You are an art director. You are shown a saved Instagram {kind}: {shown}. Look at every picture, then describe "
        "what it LOOKS like, so that a designer who never saw it could rebuild the same look for another subject.",
        "Do not judge it and do not summarise its message. Describe what is on screen.",
        "",
        "Decide `carried_by`, the one thing that makes people stop on it and share it:",
        "- pictures: photos, a meme grid, generated or illustrated scenes. Take the pictures away and nothing is left.",
        "- design: a distinctive layout, lettering or graphic system does the work; the pictures are minor or absent.",
        "- data: a table, guide, list or map of real information is the point.",
        "- words: plain text slides; the writing is the point.",
        "",
        "For every slide give its grid, what each panel shows (subject, setting, time of day, camera distance, the art "
        "style), and the text on it as written. Where it copies a known style (a game cover, a film poster, another "
        "product's screen), name that style exactly in `borrowed_style`.",
        (f"For context only, its saved summary: {meta.get('summary')}" if meta.get("summary") else ""),
        "Return ONLY the JSON object.",
    ])


def clean(raw: Any) -> dict:
    """The model's answer as a look sheet: known `carried_by`, tidy slides, strings cut to a sane length."""
    data = raw if isinstance(raw, dict) else {}
    carried = str(data.get("carried_by") or "").strip().lower()
    look: dict[str, Any] = {"carried_by": carried if carried in CARRIED_BY else "words"}
    for key, limit in (("why", 300), ("borrowed_style", 200), ("picture_style", 600), ("palette", 200),
                       ("type_feel", 200), ("aspect", 20), ("opening_line", 200)):
        look[key] = " ".join(str(data.get(key) or "").split())[:limit]
    slides = []
    for i, item in enumerate(data.get("slides") if isinstance(data.get("slides"), list) else [], 1):
        if not isinstance(item, dict):
            continue
        grid = str(item.get("grid") or "").strip().lower()
        slides.append({
            "n": i, "grid": grid if grid in GRIDS else "other",
            "panels": [" ".join(str(p).split())[:300] for p in item.get("panels") or [] if str(p).strip()][:6],
            "text_on_image": [" ".join(str(t).split())[:160] for t in item.get("text_on_image") or [] if str(t).strip()][:8],
            "job": " ".join(str(item.get("job") or "").split())[:160]})
    look["slides"] = slides[:reels.REF_MAX_SLIDES]
    return look


def ensure(db: WMVDB, row: Any, gemini: GeminiLike | None = None) -> dict | None:
    """The look sheet for a reel node: the stored one, else written now from its reference pack. None when the pack is
    not on this machine or the call fails (the caller then works from the text analysis, as before)."""
    meta = json.loads(row["meta_json"] or "{}") if row is not None else {}
    shortcode = meta.get("shortcode")
    stored = get(db, shortcode)
    if stored is not None:
        return stored
    pictures = media_parts(shortcode)
    if not pictures:
        return None
    try:
        answer = (gemini or get_gemini()).multimodal_json([build_prompt(meta, len(pictures)), *pictures], schema(), LABEL,
                                                          temperature=0.2, max_output_tokens=8192)
        look = clean(parse_json_object(answer.text))
    except Exception as e:  # noqa: BLE001 — a missing sheet must never stop an idea or a script
        log.warning("look sheet for %s failed: %s", shortcode, e)
        return None
    if not look["slides"]:
        log.warning("look sheet for %s had no slides; not stored", shortcode)
        return None
    save(db, shortcode, look, answer.usage.model or "", len(pictures))
    return look


def for_idea(db: WMVDB, idea_id: int) -> tuple[dict | None, str | None]:
    """(stored look sheet, shortcode) of the reel an idea was derived from; (None, None) when it has no reel."""
    edge = db.conn.execute("SELECT n.meta_json FROM edges e JOIN nodes n ON n.id=e.dst WHERE e.src=? AND e.type='derived_from' "
                           "AND n.type='reel' LIMIT 1", (idea_id,)).fetchone()
    if edge is None:
        return None, None
    shortcode = json.loads(edge["meta_json"] or "{}").get("shortcode")
    return get(db, shortcode), shortcode


# ── as prompt text ──

def block(look: dict | None) -> str:
    """The sheet as a prompt section; empty when there is none."""
    if not look:
        return ""
    lines = ["## What the reference looks like (written by someone who looked at every picture)",
             f"Carried by: {look.get('carried_by')}. {look.get('why') or ''}".strip()]
    for key, label in (("borrowed_style", "Borrowed style"), ("picture_style", "Picture style"), ("palette", "Palette"),
                       ("type_feel", "Lettering"), ("aspect", "Shape"), ("opening_line", "Opening line")):
        if look.get(key):
            lines.append(f"{label}: {look[key]}")
    for slide in look.get("slides") or []:
        panels = "; ".join(slide.get("panels") or [])
        text = " / ".join(slide.get("text_on_image") or [])
        lines.append(f"- Slide {slide.get('n')} [{slide.get('grid')}]: {panels}" + (f" | text: {text}" if text else "")
                     + (f" | job: {slide['job']}" if slide.get("job") else ""))
    return "\n".join(lines)
