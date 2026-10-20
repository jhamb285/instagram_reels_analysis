"""Prompts, output parsing, brand checks and the mock LLM for idea discovery (P4).

Pure helpers with no DB access, so `ideas.py` owns the orchestration and this file stays
easy to test. The brand rules are read from the real sources when they exist
(WMV_ALL_SCRIPTS.md "Brand rules", wmv-hooks SKILL.md keepers) with a built-in fallback.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import config
from .mdparse import region

IDEA_SYSTEM = (
    "You write short-form video ideas for WMV (Where's My Vibe, wheresmyvibe.com), a free website that "
    "puts everything on tonight and this weekend in Dubai and Bangalore on one map, sorted by vibe. "
    "Faceless vertical motion graphics. Funny, simple, warm; roast the behaviour, never the person. "
    "Output ONLY one JSON object, no prose, no markdown fences."
)

FALLBACK_BRAND_RULES = """- WMV is a free website (no app): it reads every venue's Instagram stories and posts, plus ticket platforms and social sites, every day, and puts tonight and this weekend on one map, sorted by vibe.
- Only Instagram is named. Ticket platforms, maps apps and social sites stay unbranded ("ticket platforms", "your maps app").
- No "AI", no "download", no emojis, no word "exhibit", no community/chat features. Dubai and Bangalore only.
- Tone: casual, friendly, funny; roast the behaviour, never the person. End card: payoff -> "Tonight is allowed." -> wheresmyvibe.com."""

FALLBACK_KEEPERS = """- "Why does every plan die at 'idk, you pick'?" (chat bubbles, typing dots, nothing arrives)
- "Name the last new place you went to. Exactly." (empty input field, blinking caret)
- "Your phone had a big Friday. You?" (screen-time card peaking on Friday)
- "Your thumb's gone further than you." (scroll odometer)"""

HOOK_SLOTS = {
    "A": "question: a question aimed at the viewer that makes them self-diagnose a tiny real moment",
    "B": "behaviour: a playful jab at a specific behaviour the viewer recognises (roast the behaviour, not the person)",
    "C": "in-medias-res / UI: starts mid-moment on a universal phone UI (chat, caret, screen-time card, story ring)",
}

IDEA_PROMPT = """Write ONE new WMV video idea for this combination from the WMV mind map:

{tuple_block}

BRAND RULES (hard):
{brand_rules}
- Never type a number of two or more digits: use a live data token instead, e.g. {tokens}.
- Keep it simple and funny. Hooks are spoken lines of at most 12 words.

HOOKS THE CLIENT KEPT (match this energy, do not copy):
{keepers}
{positives}{negatives}
Return exactly:
{{"title": "short concept title (max 8 words)",
  "pitch": "one line: what happens in the video and why it lands",
  "hooks": {{"A": "...question...", "B": "...behaviour...", "C": "...in-medias-res UI moment..."}},
  "format": "the motion format, e.g. this-or-that split screen, myth-or-fact stamps, guess-and-reveal counter"}}

Hook A = {hook_a}
Hook B = {hook_b}
Hook C = {hook_c}
{retry}"""

TRANSFER_PROMPT = """Transfer this reference video STRUCTURE to WMV. Fill each placeholder of the structure with WMV content,
in three different variants (one per target below).

STRUCTURE: {structure}
PLACEHOLDERS (in order): {placeholders}
{structure_notes}
TARGETS:
{targets}

BRAND RULES (hard):
{brand_rules}
- Never type a number of two or more digits: use a live data token instead, e.g. {tokens}.
- Funny and simple. Hooks are spoken lines of at most 12 words.
{negatives}
Return exactly:
{{"variants": [
  {{"title": "...", "pitch": "one line", "beats": [{{"placeholder": "...", "line": "..."}}],
    "hooks": {{"A": "question", "B": "behaviour", "C": "in-medias-res UI"}}, "format": "..."}}
]}}
with exactly {count} variants, in the same order as the targets.
{retry}"""

DEFAULT_TOKENS = ("{{city_venues_scanned}}", "{{city_weekend_events}}", "{{city_venues_live}}")

# ── Brand checks (light; the full guardrails module is P3's job) ──

_BRAND_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("says AI", re.compile(r"\bA\.?I\b|\bAI-")),
    ("says download", re.compile(r"\bdownload", re.I)),
    ("says exhibit", re.compile(r"\bexhibit", re.I)),
    ("names a non-Instagram brand", re.compile(
        r"\b(tiktok|google|facebook|youtube|whatsapp|snapchat|twitter|platinumlist|eventbrite|bookmyshow|"
        r"ticketmaster|zomato|swiggy|insider\.in|district app|timeout|time out dubai|apple maps)\b", re.I)),
    ("mentions an app", re.compile(r"\b(our|the wmv|download the) app\b", re.I)),
    ("emoji", re.compile("[\U0001F300-\U0001FAFF☀-➿]")),
)
_TOKEN = re.compile(r"\{\{[a-z_]+\}\}")
_TYPED_NUMBER = re.compile(r"(?<![\w.])\d{2,}(?:[.,]\d+)?(?![\w])")


def brand_flags(text: str) -> list[str]:
    """Brand-rule breaks in generated copy: AI/download/exhibit, other brands, emojis, typed 2+ digit numbers."""
    flags = [label for label, pattern in _BRAND_PATTERNS if pattern.search(text or "")]
    if _TYPED_NUMBER.search(_TOKEN.sub("", text or "")):
        flags.append("typed number (use a {{token}})")
    return flags


# ── Brand sources ──

@dataclass
class BrandContext:
    rules: str = FALLBACK_BRAND_RULES
    keepers: str = FALLBACK_KEEPERS
    tokens: tuple[str, ...] = DEFAULT_TOKENS
    positives: list[str] = field(default_factory=list)
    negatives: list[tuple[str, str]] = field(default_factory=list)  # (text, reason)


def load_brand_rules(hyperframes_root: Path | None = None, skills_root: Path | None = None) -> tuple[str, str]:
    """(brand rules, kept hooks) from the real files, or the built-in fallback."""
    rules, keepers = FALLBACK_BRAND_RULES, FALLBACK_KEEPERS
    scripts = Path(hyperframes_root or config.HYPERFRAMES_ROOT) / "videos/WMV_ALL_SCRIPTS.md"
    if scripts.exists():
        found = region(scripts.read_text(encoding="utf-8"), "Brand rules", level=2).strip().strip("-").strip()
        if found:
            rules = found
    skill = Path(skills_root or config.SKILLS_ROOT) / "wmv-hooks/SKILL.md"
    if skill.exists():
        kept = region(skill.read_text(encoding="utf-8"), "What the client (Arpit) actually picks", level=2)
        lines = [ln for ln in kept.splitlines() if ln.startswith("- ")]
        if lines:
            keepers = "\n".join(lines[:8])
    return rules, keepers


# ── Prompt building ──

@dataclass
class TupleText:
    """Human-readable view of one tuple, built by ideas.py from the graph snapshot."""
    angle: str
    angle_note: str
    persona: str
    persona_note: str
    emotion: str
    format: str
    structure: str | None = None
    live_hook: str | None = None
    live_hook_note: str | None = None

    def block(self) -> str:
        lines = [f"ANGLE: {self.angle}" + (f" ({self.angle_note})" if self.angle_note else ""),
                 f"PERSONA: {self.persona}" + (f" ({self.persona_note})" if self.persona_note else ""),
                 f"EMOTION: {self.emotion}",
                 f"FORMAT: {self.format}"]
        if self.structure:
            lines.append(f"STRUCTURE (borrowed from a reference reel): {self.structure}")
        if self.live_hook:
            lines.append(f"LIVE HOOK: {self.live_hook}" + (f" ({self.live_hook_note})" if self.live_hook_note else ""))
        return "\n".join(lines)


def _examples(brand: BrandContext) -> tuple[str, str]:
    pos = "".join(f"- {p}\n" for p in brand.positives[:5])
    neg = "".join(f"- {t}" + (f"  [rejected: {r}]" if r else "") + "\n" for t, r in brand.negatives[:5])
    return (f"\nRECENTLY SAVED (more like these):\n{pos}" if pos else "",
            f"\nRECENTLY REJECTED (do NOT write anything like these):\n{neg}" if neg else "")


def build_idea_prompt(tup: TupleText, brand: BrandContext, retry_flags: list[str] | None = None) -> str:
    positives, negatives = _examples(brand)
    retry = ""
    if retry_flags:
        retry = "\nYOUR LAST ATTEMPT BROKE THESE RULES, FIX THEM: " + "; ".join(retry_flags)
    return IDEA_PROMPT.format(tuple_block=tup.block(), brand_rules=brand.rules, tokens=", ".join(brand.tokens),
                              keepers=brand.keepers, positives=positives, negatives=negatives,
                              hook_a=HOOK_SLOTS["A"], hook_b=HOOK_SLOTS["B"], hook_c=HOOK_SLOTS["C"], retry=retry)


def structure_placeholders(structure: str) -> list[str]:
    parts = re.split(r"\s*(?:\+|->|→|,|\bthen\b)\s*", structure)
    return [p.strip() for p in parts if p.strip()] or [structure.strip()]


def build_transfer_prompt(structure: str, notes: str, targets: list[TupleText], brand: BrandContext,
                          retry_flags: list[str] | None = None) -> str:
    _, negatives = _examples(brand)
    target_block = "\n".join(f"{i + 1}. " + t.block().replace("\n", " | ") for i, t in enumerate(targets))
    retry = ""
    if retry_flags:
        retry = "\nYOUR LAST ATTEMPT BROKE THESE RULES, FIX THEM: " + "; ".join(retry_flags)
    return TRANSFER_PROMPT.format(structure=structure, placeholders=" | ".join(structure_placeholders(structure)),
                                  structure_notes=f"NOTES: {notes}\n" if notes else "", targets=target_block,
                                  brand_rules=brand.rules, tokens=", ".join(brand.tokens), negatives=negatives,
                                  count=len(targets), retry=retry)


# ── Output parsing ──

class IdeaParseError(ValueError):
    """The model output is not the idea JSON contract."""


def _load_json(raw: str) -> dict:
    text = (raw or "").strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    if fence:
        text = fence.group(1)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise IdeaParseError(f"model output is not valid JSON: {e}") from e
    if not isinstance(data, dict):
        raise IdeaParseError("model output must be a JSON object")
    return data


def _clean_idea(data: dict) -> dict:
    hooks = data.get("hooks")
    if isinstance(hooks, list):
        hooks = dict(zip("ABC", hooks))
    if not isinstance(hooks, dict):
        raise IdeaParseError("idea needs a 'hooks' object with A, B and C")
    out = {
        "title": str(data.get("title", "")).strip()[:120],
        "pitch": str(data.get("pitch", "")).strip()[:400],
        "hooks": {k: str(hooks.get(k, "")).strip()[:200] for k in "ABC"},
        "format": str(data.get("format", "")).strip()[:120],
    }
    if not out["title"] or not out["pitch"] or not all(out["hooks"].values()):
        raise IdeaParseError("idea needs a title, a pitch and three non-empty hooks (A, B, C)")
    beats = data.get("beats")
    if isinstance(beats, list):
        out["beats"] = [{"placeholder": str(b.get("placeholder", ""))[:120], "line": str(b.get("line", ""))[:300]}
                        for b in beats if isinstance(b, dict)]
    return out


def parse_idea(raw: str) -> dict:
    return _clean_idea(_load_json(raw))


def parse_variants(raw: str, count: int) -> list[dict]:
    data = _load_json(raw)
    variants = data.get("variants")
    if not isinstance(variants, list) or not variants:
        raise IdeaParseError("transfer output needs a non-empty 'variants' list")
    cleaned = [_clean_idea(v) for v in variants if isinstance(v, dict)]
    if len(cleaned) < count:
        raise IdeaParseError(f"expected {count} variants, got {len(cleaned)}")
    return cleaned[:count]


def idea_text(idea: dict) -> str:
    beats = " ".join(b.get("line", "") for b in idea.get("beats", []))
    return " ".join([idea.get("title", ""), idea.get("pitch", ""), *idea.get("hooks", {}).values(),
                     idea.get("format", ""), beats])


# ── Mock LLM (tests, --mock, WMV_MOCK_PROVIDERS=1) ──

_MOCK_FORMATS = ("this-or-that split screen", "myth-or-fact stamps", "guess-and-reveal counter",
                 "chat-bubble UI", "screen-time card")


def _field(prompt: str, name: str) -> str:
    m = re.search(rf"^{name}: (.+?)(?: \(|$)", prompt, re.M)
    return m.group(1).strip() if m else ""


class MockIdeaClient:
    """Deterministic, brand-clean fake of `GoogleAIClient.analyze_text` for ideas. Never touches the network."""

    model_name = "mock"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def analyze_text(self, prompt: str, system: str | None = None, max_tokens: int = 2048,
                     disable_thinking: bool = False) -> str:
        self.calls.append(prompt)
        digest = int(hashlib.sha1(prompt.encode()).hexdigest(), 16)
        if "Transfer this reference video STRUCTURE" in prompt:
            count = int(re.search(r"with exactly (\d+) variants", prompt).group(1))  # type: ignore[union-attr]
            places = re.search(r"PLACEHOLDERS \(in order\): (.+)", prompt).group(1).split(" | ")  # type: ignore[union-attr]
            targets = re.findall(r"^\d+\. ANGLE: ([^|(]+).*?PERSONA: ([^|(]+)", prompt, re.M)
            variants = []
            for i in range(count):
                angle, persona = targets[i] if i < len(targets) else ("WMV", "you")
                variants.append({
                    "title": f"{persona.strip()} meets {angle.strip().split('·')[-1].strip()} v{i + 1}",
                    "pitch": f"The reference beats, retold for {persona.strip()}: one map, tonight sorted.",
                    "beats": [{"placeholder": p, "line": f"{p.capitalize()}, but it's your Friday."} for p in places],
                    "hooks": {"A": "Where did your Friday plan go?", "B": "You opened the same story twice.",
                              "C": "Typing dots. Then nothing. Again."},
                    "format": _MOCK_FORMATS[(digest + i) % len(_MOCK_FORMATS)],
                })
            return json.dumps({"variants": variants})
        angle, persona = _field(prompt, "ANGLE"), _field(prompt, "PERSONA")
        emotion = _field(prompt, "EMOTION") or "Relief"
        short_angle = angle.split("·")[-1].strip() or "Tonight"
        first = persona.split()[-1] if persona else "you"
        return json.dumps({
            "title": f"{first}'s {emotion.lower()} check: {short_angle}"[:80],
            "pitch": f"{persona or 'The viewer'} sees their own night in a phone UI, then the map shows "
                     f"{{{{city_weekend_events}}}} things on this weekend.",
            "hooks": {"A": f"When did you last feel {emotion.lower()} on a Friday?",
                      "B": "You checked three stories and still picked the couch.",
                      "C": "Typing dots. 'idk, you pick.' Again."},
            "format": _MOCK_FORMATS[digest % len(_MOCK_FORMATS)],
        })
