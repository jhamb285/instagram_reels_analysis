"""Viral Blueprint: deconstruct one short-form video into a reusable STRUCTURE.

Port of Kashify lib/viral/deconstruct/{blueprint-prompt,blueprint-schema,parse-blueprint,
timestamps,mp4-duration,deconstruct-job}.ts. Media comes from yt-dlp via
reels_kg.download.download_reel (Instagram reels, TikTok, X), not Apify CDN URLs.

Pipeline (run_blueprint): fetch metadata → download (≤ WMV_MEDIA_MAX_BYTES) → thumbnail →
Gemini multimodal (schema JSON, 2 parse attempts) → normalize → store blueprint_json on the
`refs` row → `structure` node (transferablePattern) -derived_from-> `reel` node → delete media.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import struct
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Protocol

from pydantic import BaseModel, ValidationError

from . import config, store
from .db import WMVDB
from .gemini import GeminiLike, MediaPart, estimate_cost_usd, get_gemini, parse_json_object

log = logging.getLogger("wmv.blueprint")

Format = Literal["reel", "carousel", "image"]

HOOK_TYPES = ("question", "bold_claim", "curiosity_gap", "pattern_interrupt", "story_open", "direct_callout",
              "statistic", "contrarian", "tutorial_promise", "listicle_promise", "other")
CTA_TYPES = ("none", "comment_keyword", "follow", "link_in_bio", "save", "share", "dm", "buy", "visit_profile", "other")
CTA_PLACEMENTS = ("none", "early", "mid", "end", "caption_only")
FRAMINGS = ("closeup", "medium", "wide", "screen_recording", "b_roll", "text_only", "product_shot", "pov", "other")
SLIDE_ROLES = ("cover_hook", "body", "proof", "step", "cta", "other")
SLIDE_LAYOUTS = ("headline_only", "headline_body", "list", "quote", "image_dominant", "split", "other")
OVERLAY_POSITIONS = ("top", "center", "bottom", "mixed", "none")
OVERLAY_DENSITY = ("none", "light", "moderate", "heavy")
AUDIO_TYPES = ("talking_head", "voiceover", "trending_audio", "music_only", "silent", "mixed", "none")
AUDIO_PACE = ("slow", "medium", "fast", "unknown")
CAPTION_STRUCTURES = ("empty", "hook_only", "hook_plus_body", "list", "story", "cta_only", "other")
CAPTION_LENGTHS = ("none", "short", "medium", "long")
HASHTAG_PATTERNS = ("none", "niche", "broad", "mixed", "branded")

MAX_BEATS, MAX_SHOTS, MAX_SLIDES, MAX_LIST = 20, 25, 20, 10
PLATFORM_LABEL = {"instagram": "Instagram Reel", "tiktok": "TikTok video", "x": "X (Twitter) video"}


# ── Schema (types/viral.ts viralBlueprintSchema) ──

class TranscriptSegment(BaseModel):
    start: float
    end: float
    text: str


class Transcript(BaseModel):
    segments: list[TranscriptSegment]
    full: str


class Language(BaseModel):
    spoken: str | None
    onScreen: str | None
    isEnglish: bool


class Hook(BaseModel):
    verbatim: str | None
    type: str
    onScreenText: str | None
    durationSeconds: float | None
    whyItWorks: str


class Beat(BaseModel):
    index: int
    startSeconds: float
    endSeconds: float
    label: str
    purpose: str
    spoken: str | None
    onScreenText: str | None
    visual: str | None


class Shot(BaseModel):
    index: int
    startSeconds: float
    framing: str
    movement: str | None
    setting: str | None
    subject: str | None


class Slide(BaseModel):
    index: int
    role: str
    headline: str | None
    bodyText: str | None
    layout: str
    visual: str | None


class TextOverlay(BaseModel):
    style: str | None
    position: str
    fontFeel: str | None
    colors: str | None
    density: str
    captionsBurnedIn: bool


class Audio(BaseModel):
    type: str
    pace: str
    tone: str | None
    musicCharacter: str | None
    speechPresent: bool


class Cta(BaseModel):
    type: str
    placement: str
    verbatim: str | None


class Caption(BaseModel):
    structure: str
    length: str
    hasHookLine: bool
    hasCta: bool
    formatting: str | None


class Hashtags(BaseModel):
    count: int
    pattern: str
    examples: list[str]


class TransferablePattern(BaseModel):
    summary: str
    structureTemplate: list[str]
    whyItWorks: list[str]
    adaptationNotes: list[str]
    avoid: list[str]


class ViralBlueprint(BaseModel):
    format: Format
    durationSeconds: float | None
    analyzedSeconds: float | None
    truncated: bool
    language: Language
    transcript: Transcript | None
    hook: Hook
    beats: list[Beat]
    shots: list[Shot]
    textOverlay: TextOverlay
    audio: Audio
    cta: Cta
    caption: Caption
    hashtags: Hashtags
    slides: list[Slide]
    transferablePattern: TransferablePattern
    contentFlags: list[str]


class BlueprintParseError(ValueError):
    def __init__(self, message: str, issues: Any = None):
        super().__init__(message)
        self.issues = issues


# ── Gemini responseSchema (blueprint-schema.ts) ──

def _s(description: str | None = None, nullable: bool = False) -> dict:
    out: dict = {"type": "STRING"}
    if description:
        out["description"] = description
    if nullable:
        out["nullable"] = True
    return out


def _n(description: str | None = None, nullable: bool = False) -> dict:
    out: dict = {"type": "NUMBER"}
    if description:
        out["description"] = description
    if nullable:
        out["nullable"] = True
    return out


def _i() -> dict:
    return {"type": "INTEGER"}


def _b(description: str | None = None) -> dict:
    return {"type": "BOOLEAN", **({"description": description} if description else {})}


def _e(values: tuple[str, ...]) -> dict:
    return {"type": "STRING", "format": "enum", "enum": list(values)}


def _a(items: dict, description: str | None = None) -> dict:
    return {"type": "ARRAY", "items": items, **({"description": description} if description else {})}


def _o(properties: dict, required: list[str]) -> dict:
    return {"type": "OBJECT", "properties": properties, "required": required}


TIMECODE = 'Timecode string "M:SS" or "M:SS.s" (e.g. "0:05.2", "1:04", "1:59.5")'


def build_blueprint_schema(fmt: Format) -> dict:
    is_video = fmt == "reel"
    segment = _o({"start": _s(TIMECODE), "end": _s(TIMECODE), "text": _s()}, ["start", "end", "text"])
    beat = _o({
        "index": _i(), "start": _s(TIMECODE), "end": _s(TIMECODE),
        "label": _s("Short name of the beat, e.g. 'Hook', 'Proof 1', 'CTA'"),
        "purpose": _s("What this beat does for retention/persuasion"),
        "spoken": _s("Paraphrased summary of what is said in this beat (not verbatim)", True),
        "onScreenText": _s("On-screen text shown in this beat", True),
        "visual": _s("What the viewer sees", True),
    }, ["index", "start", "end", "label", "purpose", "spoken", "onScreenText", "visual"])
    shot = _o({"index": _i(), "at": _s(TIMECODE), "framing": _e(FRAMINGS), "movement": _s(None, True),
               "setting": _s(None, True), "subject": _s(None, True)},
              ["index", "at", "framing", "movement", "setting", "subject"])
    slide = _o({"index": _i(), "role": _e(SLIDE_ROLES), "headline": _s(None, True),
                "bodyText": _s("Body copy on the slide, condensed", True), "layout": _e(SLIDE_LAYOUTS),
                "visual": _s(None, True)}, ["index", "role", "headline", "bodyText", "layout", "visual"])
    props: dict = {
        "language": _o({"spoken": _s("BCP-47 or language name", True), "onScreen": _s(None, True),
                        "isEnglish": _b("True when English is the dominant spoken or on-screen language")},
                       ["spoken", "onScreen", "isEnglish"]),
    }
    if is_video:
        props["duration"] = _s("Total length of the video you were given, as a timecode M:SS.s")
        props["transcript"] = _o({"segments": _a(segment), "full": _s("Full verbatim transcript")}, ["segments", "full"])
    props.update({
        "hook": _o({
            "verbatim": _s("Exact opening line (spoken or on-screen) within the first 3 seconds / first slide", True),
            "type": _e(HOOK_TYPES), "onScreenText": _s(None, True),
            "durationSeconds": _n("How long the hook lasts, in seconds (a small number like 2.5)", True),
            "whyItWorks": _s("One or two sentences"),
        }, ["verbatim", "type", "onScreenText", "durationSeconds", "whyItWorks"]),
        "beats": _a(beat, "Timestamped narrative beats in order" if is_video
                    else "Narrative beats across slides (use slide index ranges as seconds)"),
        "shots": _a(shot, "Shot list in order" if is_video else "Leave empty for static posts"),
        "textOverlay": _o({"style": _s(None, True), "position": _e(OVERLAY_POSITIONS), "fontFeel": _s(None, True),
                           "colors": _s(None, True), "density": _e(OVERLAY_DENSITY), "captionsBurnedIn": _b()},
                          ["style", "position", "fontFeel", "colors", "density", "captionsBurnedIn"]),
        "audio": _o({"type": _e(AUDIO_TYPES), "pace": _e(AUDIO_PACE), "tone": _s(None, True),
                     "musicCharacter": _s(None, True), "speechPresent": _b()},
                    ["type", "pace", "tone", "musicCharacter", "speechPresent"]),
        "cta": _o({"type": _e(CTA_TYPES), "placement": _e(CTA_PLACEMENTS), "verbatim": _s(None, True)},
                  ["type", "placement", "verbatim"]),
        "caption": _o({"structure": _e(CAPTION_STRUCTURES), "length": _e(CAPTION_LENGTHS), "hasHookLine": _b(),
                       "hasCta": _b(), "formatting": _s("Line breaks, emojis, lists…", True)},
                      ["structure", "length", "hasHookLine", "hasCta", "formatting"]),
        "hashtags": _o({"count": _i(), "pattern": _e(HASHTAG_PATTERNS), "examples": _a(_s())},
                       ["count", "pattern", "examples"]),
        "slides": _a(slide, "Leave empty for videos" if is_video else "One entry per slide/image"),
        "transferablePattern": _o({
            "summary": _s("Two-sentence, topic-agnostic description of the reusable formula"),
            "structureTemplate": _a(_s(), "Ordered template steps, e.g. 'Contrarian claim → 3 rapid proof points → reveal → CTA'"),
            "whyItWorks": _a(_s()),
            "adaptationNotes": _a(_s(), "How a different creator in a different niche would apply it"),
            "avoid": _a(_s(), "Elements specific to this creator that must NOT be copied (their story, names, brand, exact phrases)"),
        }, ["summary", "structureTemplate", "whyItWorks", "adaptationNotes", "avoid"]),
        "contentFlags": _a(_s(), "e.g. income_claim, health_claim, minors_present, brand_logo, copyrighted_music"),
    })
    required = ["language", *(["duration", "transcript"] if is_video else []), "hook", "beats", "shots",
                "textOverlay", "audio", "cta", "caption", "hashtags", "slides", "transferablePattern", "contentFlags"]
    return _o(props, required)


# ── Prompt (blueprint-prompt.ts) ──

ROLE = ("You are a short-form content strategist who deconstructs short-form videos into reusable STRUCTURAL "
        "blueprints. You describe mechanics — hook type, pacing, beats, visual approach, CTA placement — so that a "
        "completely different creator in a different niche can reuse the structure without copying any wording, "
        "story or footage.")

RULES = """Rules:
- Return ONLY the JSON object requested. No prose outside JSON.
- Verbatim text is allowed ONLY in: transcript, hook.verbatim, cta.verbatim, slide headline/bodyText. Everywhere else describe, don't quote.
- Never speculate about the creator's identity, private life or motives.
- Detect language honestly: isEnglish=true only if English is the dominant spoken OR on-screen language.
- Every timecode (segment start/end, beat start/end, shot at, video duration) is a STRING in M:SS or M:SS.s form, e.g. "0:05.2", "0:59", "1:04", "1:59.5". Never bare seconds. List segments, beats and shots in chronological order; beats must not overlap.
- transferablePattern must be topic-agnostic: replace niche-specific nouns with placeholders like [audience], [outcome], [product].
- transferablePattern.avoid must list the elements that belong to THIS creator only (personal anecdotes, names, brand phrases, exact hooks).
- If something is not present, use null / empty arrays / "none" enums — do not invent."""


@dataclass
class PromptContext:
    format: Format = "reel"
    caption: str | None = None
    hashtags: list[str] = field(default_factory=list)
    duration_seconds: float | None = None
    analyze_seconds: float | None = None
    truncated: bool = False
    slide_count: int = 0
    views: int | None = None
    likes: int | None = None
    comments: int | None = None
    platform: str = "instagram"


def _metrics_line(ctx: PromptContext) -> str:
    parts = [f"{ctx.views} views" if ctx.views is not None else None,
             f"{ctx.likes} likes" if ctx.likes is not None else None,
             f"{ctx.comments} comments" if ctx.comments is not None else None]
    parts = [p for p in parts if p]
    return f"Public metrics (context only): {', '.join(parts)}." if parts else ""


def _caption_block(ctx: PromptContext) -> str:
    caption = (ctx.caption or "").strip()
    tags = " ".join(f"#{h}" for h in ctx.hashtags) if ctx.hashtags else "(none)"
    return f'Caption:\n"""{caption or "(no caption)"}"""\nHashtags: {tags}'


def build_reel_prompt(ctx: PromptContext) -> str:
    if ctx.truncated and ctx.analyze_seconds:
        window = (f"Only the first {ctx.analyze_seconds:g} seconds of a {ctx.duration_seconds or '?'}-second video are "
                  f"provided. Analyze that window only; end your beats at {ctx.analyze_seconds:g}s.")
    elif ctx.duration_seconds:
        window = f"The full video is provided ({ctx.duration_seconds:g}s)."
    else:
        window = ("The full video is provided. Report its exact length in `duration` (M:SS.s) and analyze ALL of it — "
                  "the transcript must cover the entire video.")
    known = ""
    if ctx.duration_seconds:
        d = ctx.duration_seconds
        known = f"Known video length: {int(d // 60)}:{int(d % 60):02d} — timecodes must stay within this range."
    lines = [
        ROLE, "",
        f"Task: watch the attached {PLATFORM_LABEL.get(ctx.platform, 'short-form video')} (video + audio) and produce a Viral Blueprint JSON.",
        window, known, _metrics_line(ctx), _caption_block(ctx), "",
        "Produce:",
        "1. transcript: verbatim, timestamped segments (start/end as M:SS.s timecodes) covering the WHOLE video + full text. Empty if no speech.",
        "2. language: spoken and on-screen language, isEnglish.",
        "3. hook: the exact opening line within the first 3 seconds, its type, on-screen text and why it works.",
        "4. beats: 4–12 ordered beats with start/end timecodes, a label, purpose, paraphrased spoken content, on-screen text and visual.",
        "5. shots: shot list (framing, movement, setting, subject) at each cut.",
        "6. textOverlay: style, position, font feel, colors, density, burned-in captions.",
        "7. audio: talking head vs voiceover vs music, pace, tone.",
        "8. cta: type, placement (early/mid/end/caption_only/none) and verbatim line if any.",
        "9. caption + hashtags structure.",
        "10. slides: empty array for videos.",
        "11. transferablePattern: the reusable formula (summary, structureTemplate, whyItWorks, adaptationNotes, avoid).",
        "12. contentFlags: any sensitive elements (income_claim, health_claim, minors_present, brand_logo, copyrighted_music, other).",
        "", RULES,
    ]
    return "\n".join(line for line in lines if line is not None)


def build_image_prompt(ctx: PromptContext) -> str:
    return "\n".join([
        ROLE, "",
        "Task: analyze the attached single image post and produce a Viral Blueprint JSON.",
        _metrics_line(ctx), _caption_block(ctx), "",
        "Produce: language (on-screen), hook (headline/on-image text verbatim or the caption's first line if the image "
        "has no text), one slide entry describing the image (role, headline, bodyText via OCR, layout, visual), beats "
        "describing the caption's narrative arc (use 0–1 ranges), empty shots, textOverlay, audio type 'none', cta, "
        "caption/hashtags structure, transferablePattern, contentFlags.",
        "", RULES,
    ])


RETRY_NOTE = ("RETRY: The previous answer was not valid for the schema. Return strictly valid JSON, keep strings "
              "short, and include every required field.")


# ── Timestamps (timestamps.ts) ──

def looks_like_minute_encoded(value: float, duration: float | None) -> bool:
    if value < 100:
        return False
    if value % 100 >= 60:
        return False
    return duration is None or value > duration + 1


def minute_encoded_to_seconds(value: float) -> float:
    minutes = int(value // 100)
    return round(minutes * 60 + (value - minutes * 100), 2)


def repair_timestamp(value: float | None, duration: float | None, max_seconds: float | None) -> float:
    if value is None or value != value or value < 0:
        return 0.0
    v = minute_encoded_to_seconds(value) if looks_like_minute_encoded(value, duration) else value
    if max_seconds is not None and v > max_seconds:
        v = max_seconds
    return round(v, 2)


def repair_reported_duration(value: float | None) -> float | None:
    if value is None or value != value or value <= 0 or value > 24 * 3600:
        return None
    return value


_TC_RE = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:\.\d+)?)$")


def parse_timecode(value: Any, duration: float | None) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if value != value or value < 0:
            return None
        return minute_encoded_to_seconds(value) if looks_like_minute_encoded(value, duration) else float(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return parse_timecode(float(text), duration)
    match = _TC_RE.match(text)
    if not match:
        return None
    hours = int(match.group(1)) if match.group(1) else 0
    minutes, seconds = int(match.group(2)), float(match.group(3))
    if seconds >= 60:
        return None
    return round(hours * 3600 + minutes * 60 + seconds, 2)


def enforce_monotonic(items: list[dict]) -> list[dict]:
    prev_end = 0.0
    out = []
    for item in items:
        start, end = item["start"], item["end"]
        if start < prev_end - 0.5:
            start = prev_end
        if end < start:
            end = start
        prev_end = end
        out.append({**item, "start": start, "end": end})
    return out


# ── Normalizer (parse-blueprint.ts) ──

def _str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value == value:
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _bool(value: Any, fallback: bool = False) -> bool:
    return value if isinstance(value, bool) else fallback


def _arr(value: Any) -> list:
    return value if isinstance(value, list) else []


def _obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _str_list(value: Any, max_items: int = MAX_LIST) -> list[str]:
    return [s for s in (_str(v) for v in _arr(value)) if s][:max_items]


def _enum(value: Any, options: tuple[str, ...], fallback: str) -> str:
    return value if isinstance(value, str) and value in options else fallback


def normalize_blueprint(raw: Any, fmt: Format = "reel", duration_seconds: float | None = None,
                        analyzed_seconds: float | None = None, truncated: bool = False) -> ViralBlueprint:
    """Lenient normalizer: coerce whatever the model returned into a valid ViralBlueprint."""
    root = _obj(raw)
    if not root:
        raise BlueprintParseError("Empty blueprint payload")

    reported = repair_reported_duration(parse_timecode(root.get("duration", root.get("durationSeconds")), None))
    known = duration_seconds if duration_seconds is not None else reported
    max_seconds = (analyzed_seconds if analyzed_seconds is not None else known) if fmt == "reel" else None

    def tc(value: Any) -> float | None:
        return parse_timecode(value, known)

    def clamp(n: float | None) -> float:
        return repair_timestamp(n, known, max_seconds) if fmt == "reel" else max(0.0, n or 0.0)

    def within(raw_start: float | None) -> bool:
        if max_seconds is None or raw_start is None:
            return True
        return repair_timestamp(raw_start, known, None) < max_seconds

    language = _obj(root.get("language"))
    transcript_raw = _obj(root.get("transcript"))
    segs = []
    for seg in _arr(transcript_raw.get("segments")):
        s = _obj(seg)
        text = _str(s.get("text")) or ""
        raw_start = tc(s.get("start"))
        if not within(raw_start) or not text:
            continue
        start = clamp(raw_start)
        segs.append({"start": start, "end": max(start, clamp(tc(s.get("end")))), "text": text})
    segments = enforce_monotonic(segs)
    full = _str(transcript_raw.get("full")) or " ".join(s["text"] for s in segments)
    transcript = {"segments": segments, "full": full} if fmt == "reel" else None

    beats_raw = []
    for b in _arr(root.get("beats")):
        o = _obj(b)
        if not within(tc(o.get("start", o.get("startSeconds")))):
            continue
        start = clamp(tc(o.get("start", o.get("startSeconds"))))
        end = max(start, clamp(tc(o.get("end", o.get("endSeconds")))))
        beats_raw.append({"start": start, "end": end, "label": _str(o.get("label")) or f"Beat {len(beats_raw) + 1}",
                          "purpose": _str(o.get("purpose")) or "", "spoken": _str(o.get("spoken")),
                          "onScreenText": _str(o.get("onScreenText")), "visual": _str(o.get("visual"))})
    beats = [
        {"index": i, "startSeconds": b["start"], "endSeconds": b["end"], "label": b["label"], "purpose": b["purpose"],
         "spoken": b["spoken"], "onScreenText": b["onScreenText"], "visual": b["visual"]}
        for i, b in enumerate(enforce_monotonic(beats_raw[:MAX_BEATS]))
    ]

    shots, prev_shot = [], 0.0
    for s in _arr(root.get("shots")):
        o = _obj(s)
        if not within(tc(o.get("at", o.get("startSeconds")))):
            continue
        at = clamp(tc(o.get("at", o.get("startSeconds"))))
        if at < prev_shot - 0.5:
            at = prev_shot
        prev_shot = at
        shots.append({"index": len(shots), "startSeconds": at, "framing": _enum(o.get("framing"), FRAMINGS, "other"),
                      "movement": _str(o.get("movement")), "setting": _str(o.get("setting")),
                      "subject": _str(o.get("subject"))})
    shots = shots[:MAX_SHOTS]

    slides = []
    for i, s in enumerate(_arr(root.get("slides"))):
        o = _obj(s)
        slides.append({"index": o["index"] if isinstance(o.get("index"), int) else i,
                       "role": _enum(o.get("role"), SLIDE_ROLES, "other"), "headline": _str(o.get("headline")),
                       "bodyText": _str(o.get("bodyText")), "layout": _enum(o.get("layout"), SLIDE_LAYOUTS, "other"),
                       "visual": _str(o.get("visual"))})
    slides = [{**s, "index": i} for i, s in enumerate(sorted(slides, key=lambda s: s["index"])[:MAX_SLIDES])]

    overlay, audio, cta = _obj(root.get("textOverlay")), _obj(root.get("audio")), _obj(root.get("cta"))
    caption, hashtags, pattern = _obj(root.get("caption")), _obj(root.get("hashtags")), _obj(root.get("transferablePattern"))
    hook = _obj(root.get("hook"))
    spoken, on_screen = _str(language.get("spoken")), _str(language.get("onScreen"))
    is_english = language["isEnglish"] if isinstance(language.get("isEnglish"), bool) else bool(
        re.match(r"^en(g|glish)?\b", spoken or "", re.I) or re.match(r"^en(g|glish)?\b", on_screen or "", re.I))
    examples = [h.lstrip("#") for h in _str_list(hashtags.get("examples"))]

    candidate = {
        "format": fmt,
        "durationSeconds": duration_seconds if duration_seconds is not None else reported,
        "analyzedSeconds": analyzed_seconds,
        "truncated": truncated,
        "language": {"spoken": spoken, "onScreen": on_screen, "isEnglish": is_english},
        "transcript": transcript,
        "hook": {"verbatim": _str(hook.get("verbatim")), "type": _enum(hook.get("type"), HOOK_TYPES, "other"),
                 "onScreenText": _str(hook.get("onScreenText")), "durationSeconds": _num(hook.get("durationSeconds")),
                 "whyItWorks": _str(hook.get("whyItWorks")) or ""},
        "beats": beats,
        "shots": shots,
        "textOverlay": {"style": _str(overlay.get("style")), "position": _enum(overlay.get("position"), OVERLAY_POSITIONS, "none"),
                        "fontFeel": _str(overlay.get("fontFeel")), "colors": _str(overlay.get("colors")),
                        "density": _enum(overlay.get("density"), OVERLAY_DENSITY, "none"),
                        "captionsBurnedIn": _bool(overlay.get("captionsBurnedIn"))},
        "audio": {"type": _enum(audio.get("type"), AUDIO_TYPES, "mixed" if fmt == "reel" else "none"),
                  "pace": _enum(audio.get("pace"), AUDIO_PACE, "unknown"), "tone": _str(audio.get("tone")),
                  "musicCharacter": _str(audio.get("musicCharacter")),
                  "speechPresent": _bool(audio.get("speechPresent"), len(segments) > 0)},
        "cta": {"type": _enum(cta.get("type"), CTA_TYPES, "none"), "placement": _enum(cta.get("placement"), CTA_PLACEMENTS, "none"),
                "verbatim": _str(cta.get("verbatim"))},
        "caption": {"structure": _enum(caption.get("structure"), CAPTION_STRUCTURES, "other"),
                    "length": _enum(caption.get("length"), CAPTION_LENGTHS, "none"),
                    "hasHookLine": _bool(caption.get("hasHookLine")), "hasCta": _bool(caption.get("hasCta")),
                    "formatting": _str(caption.get("formatting"))},
        "hashtags": {"count": max(0, round(_num(hashtags.get("count")) or len(examples))),
                     "pattern": _enum(hashtags.get("pattern"), HASHTAG_PATTERNS, "none"), "examples": examples},
        "slides": slides,
        "transferablePattern": {"summary": _str(pattern.get("summary")) or "",
                                "structureTemplate": _str_list(pattern.get("structureTemplate"), 12),
                                "whyItWorks": _str_list(pattern.get("whyItWorks")),
                                "adaptationNotes": _str_list(pattern.get("adaptationNotes")),
                                "avoid": _str_list(pattern.get("avoid"))},
        "contentFlags": _str_list(root.get("contentFlags")),
    }
    try:
        bp = ViralBlueprint.model_validate(candidate)
    except ValidationError as e:
        raise BlueprintParseError("Blueprint failed validation", e.errors()) from e
    if not bp.transferablePattern.summary and not bp.beats and not bp.hook.verbatim:
        raise BlueprintParseError("Blueprint has no usable content")
    return bp


def parse_blueprint_response(text: str, **ctx: Any) -> ViralBlueprint:
    try:
        raw = parse_json_object(text)
    except (ValueError, json.JSONDecodeError) as e:
        raise BlueprintParseError(str(e)) from e
    return normalize_blueprint(raw, **ctx)


# ── MP4 duration without external tools (mp4-duration.ts) ──

def _iter_boxes(buf: bytes, start: int, end: int):
    offset = start
    while offset + 8 <= end:
        size = struct.unpack_from(">I", buf, offset)[0]
        box_type = buf[offset + 4:offset + 8].decode("latin1")
        header = 8
        if size == 1:
            if offset + 16 > end:
                return
            size = struct.unpack_from(">Q", buf, offset + 8)[0]
            header = 16
        elif size == 0:
            size = end - offset
        if size < header:
            return
        yield box_type, offset, min(end, offset + size), offset + header
        offset += size


def _find_box(buf: bytes, start: int, end: int, path: list[str]):
    head, rest = path[0], path[1:]
    for box_type, _s, box_end, payload in _iter_boxes(buf, start, end):
        if box_type != head:
            continue
        return (box_type, _s, box_end, payload) if not rest else _find_box(buf, payload, box_end, rest)
    return None


def _mvhd_duration(buf: bytes) -> float | None:
    box = _find_box(buf, 0, len(buf), ["moov", "mvhd"])
    if not box:
        return None
    s = box[3]
    try:
        if buf[s] == 1:
            timescale = struct.unpack_from(">I", buf, s + 20)[0]
            duration = struct.unpack_from(">Q", buf, s + 24)[0]
        else:
            timescale = struct.unpack_from(">I", buf, s + 12)[0]
            duration = struct.unpack_from(">I", buf, s + 16)[0]
    except (struct.error, IndexError):
        return None
    return duration / timescale if timescale > 0 else None


def _sidx_duration(buf: bytes) -> float | None:
    for box_type, _s, box_end, s in _iter_boxes(buf, 0, len(buf)):
        if box_type != "sidx":
            continue
        try:
            version = buf[s]
            timescale = struct.unpack_from(">I", buf, s + 8)[0]
            cursor = s + 12 + (16 if version == 1 else 8) + 2
            count = struct.unpack_from(">H", buf, cursor)[0]
            cursor += 2
            total = 0
            for _ in range(count):
                if cursor + 12 > box_end:
                    break
                total += struct.unpack_from(">I", buf, cursor + 4)[0]
                cursor += 12
            if timescale > 0:
                return total / timescale
        except (struct.error, IndexError):
            continue
    return None


def read_mp4_duration_seconds(buf: bytes) -> float | None:
    """moov→mvhd first, then sidx (fragmented MP4 as Instagram serves it)."""
    for reader in (_mvhd_duration, _sidx_duration):
        value = reader(buf)
        if value is not None and value > 0:
            return value
    return None


# ── Media (yt-dlp via reels_kg.download) ──

class MediaError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def detect_platform(url: str) -> str:
    from ..download import is_tiktok_url, is_tweet_url

    if is_tiktok_url(url):
        return "tiktok"
    if is_tweet_url(url):
        return "x"
    if re.search(r"(^|[/.])instagram\.com/", url):
        return "instagram"
    raise MediaError("unsupported_url", f"Only Instagram reels, TikTok and X video URLs are supported: {url}")


def canonical_url(url: str) -> tuple[str, str, str]:
    """(platform, normalized url, shortcode). Raises MediaError for unsupported URLs."""
    from ..download import detect_post_type, extract_shortcode, normalize_url

    url = url.strip()
    platform = detect_platform(url)
    try:
        if platform == "instagram" and detect_post_type(url) == "carousel":
            raise MediaError("unsupported_media", "Instagram carousels (/p/) are not supported yet; paste a reel URL")
        return platform, normalize_url(url), extract_shortcode(url)
    except ValueError as e:
        raise MediaError("unsupported_url", str(e)) from e


@dataclass
class DownloadedMedia:
    path: Path | None
    meta: dict
    thumbnail: Path | None = None


class Downloader(Protocol):
    def fetch(self, url: str, shortcode: str, out_dir: Path) -> DownloadedMedia: ...


def _yt_dlp_metadata(url: str) -> dict:
    try:
        proc = subprocess.run([sys.executable, "-m", "yt_dlp", "--dump-json", "--no-download", "--no-warnings", url],
                              capture_output=True, text=True, timeout=60)
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout.splitlines()[0])
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError) as e:
        log.warning("yt-dlp metadata failed for %s: %s", url, e)
    return {}


def make_thumbnail(video: Path, out: Path) -> Path | None:
    if not shutil.which("ffmpeg"):
        return None
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", "1", "-i", str(video), "-frames:v", "1",
                        "-vf", "scale=360:-2", str(out)], check=True, capture_output=True, timeout=60)
    except (subprocess.SubprocessError, OSError):
        return None
    return out if out.exists() else None


class YtDlpDownloader:
    """Metadata + video through reels_kg.download.download_reel (yt-dlp)."""

    def fetch(self, url: str, shortcode: str, out_dir: Path) -> DownloadedMedia:
        from ..download import download_reel

        meta = _yt_dlp_metadata(url)
        declared = meta.get("filesize") or meta.get("filesize_approx") or 0
        if declared and declared > config.WMV_MEDIA_MAX_BYTES:
            raise MediaError("media_too_large", f"{declared} bytes > cap {config.WMV_MEDIA_MAX_BYTES}")
        try:
            path_str, _hash = download_reel(url, out_dir)
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            raise MediaError("media_unavailable", f"yt-dlp could not download {url}: {getattr(e, 'stderr', '') or e}") from e
        path = Path(path_str)
        if path.stat().st_size > config.WMV_MEDIA_MAX_BYTES:
            path.unlink(missing_ok=True)
            raise MediaError("media_too_large", f"downloaded file exceeds {config.WMV_MEDIA_MAX_BYTES} bytes")
        thumb = make_thumbnail(path, out_dir / "thumbs" / f"{shortcode}.jpg")
        return DownloadedMedia(path=path, meta=meta, thumbnail=thumb)


def get_downloader() -> Downloader:
    if config.WMV_MOCK_PROVIDERS:
        from .mock_providers import MockDownloader

        return MockDownloader()
    return YtDlpDownloader()


# ── Graph persistence ──

PLACEHOLDER_RE = re.compile(r"\[[a-zA-Z][a-zA-Z _/-]{1,30}\]")


def structure_title(bp: ViralBlueprint, ref_id: int) -> str:
    summary = bp.transferablePattern.summary or (bp.transferablePattern.structureTemplate or ["Structure"])[0]
    first = re.split(r"(?<=[.!?])\s", summary.strip())[0]
    if len(first) > 90:
        first = first[:87].rstrip() + "..."
    return f"{first} (ref {ref_id})"


def persist_graph(db: WMVDB, ref: dict, bp: ViralBlueprint) -> tuple[int, int]:
    """Upsert the reel node and a `structure` node (derived_from the reel). Returns (reel_id, structure_id)."""
    meta = ref.get("meta", {})
    existing = db.find_nodes_by_meta("reel", "url", ref["url"])
    if existing:
        reel_id = int(existing[0]["id"])
    else:
        who = f"@{ref['creator']}" if ref.get("creator") else ref["platform"]
        reel_id = db.upsert_node(
            "reel", f"{who} ({meta.get('shortcode', ref['id'])})", body=bp.hook.verbatim or "", status="active",
            source_file="wmv:refs", source_anchor=f"refs.id={ref['id']}",
            meta={"url": ref["url"], "shortcode": meta.get("shortcode"), "platform": ref["platform"],
                  "ref_id": ref["id"], "views": ref.get("views"), "duration_seconds": bp.durationSeconds})
    tp = bp.transferablePattern
    body_parts = [tp.summary]
    if tp.structureTemplate:
        body_parts.append("Template: " + " → ".join(tp.structureTemplate))
    if tp.whyItWorks:
        body_parts.append("Why it works: " + "; ".join(tp.whyItWorks))
    if tp.adaptationNotes:
        body_parts.append("Adapt: " + "; ".join(tp.adaptationNotes))
    placeholders = sorted(set(PLACEHOLDER_RE.findall(" ".join([tp.summary, *tp.structureTemplate, *tp.adaptationNotes]))))
    structure_id = db.upsert_node(
        "structure", structure_title(bp, ref["id"]), body="\n\n".join(p for p in body_parts if p), status="new",
        source_file="wmv:refs", source_anchor=f"refs.id={ref['id']}",
        meta={"ref_id": ref["id"], "hook_type": bp.hook.type, "template": tp.structureTemplate,
              "placeholders": placeholders, "platform": ref["platform"], "url": ref["url"], "blueprint": True})
    db.upsert_edge(structure_id, reel_id, "derived_from", evidence=f"blueprint of {ref['url']}")
    return reel_id, structure_id


# ── Job (deconstruct-job.ts) ──

@dataclass
class BlueprintOutcome:
    ref_id: int
    structure_node_id: int
    reel_node_id: int
    cost_usd: float
    warnings: list[str]
    model: str


def run_blueprint(db: WMVDB, ref_id: int, gemini: GeminiLike | None = None, downloader: Downloader | None = None,
                  progress: Callable[[str], None] = lambda _s: None) -> BlueprintOutcome:
    store.ensure_schema(db)
    ref = store.get_ref(db, ref_id)
    if ref is None:
        raise MediaError("not_found", f"ref {ref_id} not found")
    gemini = gemini or get_gemini()
    downloader = downloader or get_downloader()
    meta = ref["meta"]
    out_dir = Path(config.WMV_MEDIA_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    media: DownloadedMedia | None = None
    cost = 0.0
    try:
        progress("fetch_media")
        media = downloader.fetch(ref["url"], meta.get("shortcode") or str(ref_id), out_dir)
        info = media.meta or {}
        duration = _num(info.get("duration"))
        if media.path is not None and media.path.exists():
            with media.path.open("rb") as fh:
                head = fh.read(min(media.path.stat().st_size, 8 * 1024 * 1024))
            measured = read_mp4_duration_seconds(head)
            if measured:
                duration = round(measured, 2)
        truncated = duration is not None and duration > config.REEL_HARD_MAX_SECONDS
        analyzed = config.REEL_HARD_MAX_SECONDS if truncated else duration
        if truncated:
            warnings.append(f"truncated_to_{config.REEL_HARD_MAX_SECONDS}s")
        elif duration is not None and duration > config.REEL_MAX_SECONDS:
            warnings.append("long_reel")
        creator = info.get("uploader_id") or info.get("uploader") or info.get("channel") or ref.get("creator")
        store.update_ref(db, ref_id, status="downloaded", creator=creator,
                         views=info.get("view_count"), likes=info.get("like_count"),
                         meta={"caption": info.get("description") or meta.get("caption"),
                               "creator_name": info.get("uploader") or meta.get("creator_name"),
                               "duration_seconds": duration,
                               "thumbnail": media.thumbnail.name if media.thumbnail else meta.get("thumbnail")})
        ref = store.get_ref(db, ref_id) or ref

        progress("analyze")
        caption = ref["meta"].get("caption")
        ctx = PromptContext(format="reel", caption=caption, hashtags=re.findall(r"#(\w+)", caption or "")[:30],
                            duration_seconds=duration, analyze_seconds=analyzed, truncated=truncated,
                            views=ref.get("views"), likes=ref.get("likes"), comments=info.get("comment_count"),
                            platform=ref["platform"])
        parts: list = []
        if media.path is not None:
            parts.append(MediaPart(mime_type="video/mp4", path=media.path, label=f"reel-{meta.get('shortcode')}",
                                   start_offset="0s" if truncated else None,
                                   end_offset=f"{config.REEL_HARD_MAX_SECONDS}s" if truncated else None))
        prompt = build_reel_prompt(ctx)
        parts.append(prompt)
        blueprint: ViralBlueprint | None = None
        last_error: BlueprintParseError | None = None
        model = ""
        for attempt in (1, 2):
            attempt_parts = parts if attempt == 1 else [*parts, RETRY_NOTE]
            result = gemini.multimodal_json(attempt_parts, build_blueprint_schema("reel"), "wmv_deconstruct",
                                            temperature=0.2 if attempt == 1 else 0.1)
            model = result.usage.model
            prompt_tokens = result.usage.prompt_tokens or int(
                len(prompt) / 4 + (duration or 30) * config.GEMINI_VIDEO_TOKENS_PER_SECOND)
            output_tokens = result.usage.output_tokens or int(len(result.text) / 4)
            cost += estimate_cost_usd(prompt_tokens, output_tokens)
            progress("parse")
            try:
                blueprint = parse_blueprint_response(result.text, fmt="reel", duration_seconds=duration,
                                                     analyzed_seconds=analyzed, truncated=truncated)
                break
            except BlueprintParseError as e:
                last_error = e
        if blueprint is None:
            raise MediaError("ai_failed", f"blueprint unparseable: {last_error}")
        if duration is None and blueprint.durationSeconds is not None:
            analyzed = min(blueprint.durationSeconds, config.REEL_HARD_MAX_SECONDS)
            blueprint = blueprint.model_copy(update={"analyzedSeconds": analyzed})
            if blueprint.durationSeconds > config.REEL_MAX_SECONDS:
                warnings.append("long_reel")
        # Kashify blocks non-English sources; WMV keeps them (structure is what we reuse) with a note.
        detected = blueprint.language.spoken or blueprint.language.onScreen
        if not blueprint.language.isEnglish and detected and not re.match(r"^(en|eng|english)\b", detected, re.I):
            warnings.append("non_english_source")
        if not (blueprint.transcript and blueprint.transcript.full) and blueprint.audio.speechPresent:
            warnings.append("no_transcript")
        if not blueprint.audio.speechPresent:
            warnings.append("no_speech")

        progress("persist")
        reel_id, structure_id = persist_graph(db, ref, blueprint)
        store.update_ref(db, ref_id, status="blueprinted", blueprint=blueprint.model_dump(),
                         meta={"structure_node_id": structure_id, "reel_node_id": reel_id, "warnings": warnings,
                               "model": model, "cost_usd": round(cost, 6)})
        return BlueprintOutcome(ref_id, structure_id, reel_id, cost, warnings, model)
    except Exception as e:
        code = getattr(e, "code", "ai_failed")
        store.update_ref(db, ref_id, status="failed", error=f"{code}: {e}", meta={"cost_usd": round(cost, 6)})
        try:
            e.cost_usd = cost  # type: ignore[attr-defined]  # so the job ledger still counts spend
        except AttributeError:
            pass
        raise
    finally:
        if media is not None and media.path is not None:
            media.path.unlink(missing_ok=True)  # keep only the thumbnail
