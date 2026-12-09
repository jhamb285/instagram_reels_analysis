"""Server-side check of a carousel spec against carousels/SPEC.md (a small port of the kit's lint.mjs).

`validate(spec)` returns a list of plain-English problems (empty = fine). It checks the shape the kit needs:
required keys, layout names and order, 7-9 slides, three different cover hooks, word limits per field, and the
WMV copy rules (no emoji, no "AI"/"download"/"exhibit", no other brand names, no typed numbers of two digits or
more). It does not know the facts sheet or the footage index, so unknown {{tokens}} and clip ids are left to the
kit's own lint, which runs on the Mac at render time and whose failure text lands on the render request.

A matched carousel (top level `match`, made from a reference post) keeps the reference's slide plan: cover first,
close last, 3-20 slides. Its slides may carry `panels` (pictures with the words laid over them, design `panel-grid`);
`match.pictures` holds one image brief per picture, which the Mac builder generates (scripts/gen-image.py).
"""
from __future__ import annotations

import re
from typing import Any

from . import config, guardrails

CITIES = ("dubai", "bangalore")
SHAPES = ("guess-reveal", "this-or-that", "myth-fact", "guide", "persona-story", "timeline", "anatomy", "map-tour",
          "league", "which-one", "machine", "send-this")
MECHANICS = ("guess", "pick-a-side", "find-yourself", "save", "send")
HOOK_TYPES = ("question", "jab", "guess-reveal", "phone-moment")
ANGLES = ("A1", "A2", "A4", "A5", "A6", "A7", "A8", "A9", "A10", "A11", "A12")
BODY_LAYOUTS = ("stat", "list", "chat", "card", "map", "story", "compare", "mythfact", "poll", "type")
LAYOUTS = ("cover", "stake", *BODY_LAYOUTS, "recap", "close")
STYLES = ("type-led", "big-number", "story-frame", "map", "chat", "event-cards", "cream", "marker")
STYLE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")  # the kit also accepts design-module slugs
ID_RE = re.compile(r"^([a-ix])\d{2}-[a-z0-9]+(?:-[a-z0-9]+)*$")
HASHTAG_RE = re.compile(r"^[a-z0-9_]+$")
PILLARS = ("FOMO", "Loss Aversion", "Social Proof", "Bandwagon", "Social Proof / Bandwagon", "Scarcity", "Urgency",
           "Scarcity / Urgency", "Identity", "Tribalism", "Identity / Tribalism", "Reciprocity", "Curiosity Gap",
           "Anchoring", "Zeigarnik Effect", "Paradox of Choice", "Mere Exposure", "Peak-End Rule", "Endowment Effect",
           "Cognitive Fluency", "Authority Bias", "Nostalgia", "Aspirational Identity", "Contrast Effect",
           "IKEA Effect", "Reactance", "Pratfall Effect", "Commitment & Consistency")
VERDICTS = ("Myth", "Fact", "Half true")
ASK_TYPES = ("save", "send", "comment")
REQUIRED = ("id", "series", "city", "title", "angle", "pillar", "shape", "mechanic", "styles", "date_bound", "hooks",
            "slides", "caption", "hashtags", "alt")
SLIDE_COUNT = (7, 9)
BODY_COUNT = (3, 5)
MATCH_SLIDE_COUNT = (3, 20)  # a matched carousel follows its reference; 20 is Instagram's limit
CARRIED_BY = ("pictures", "design", "data", "words")
PANEL_GRIDS = {"split-2": 2, "grid-4": 4, "full": 1}
BANNER_TONES = ("pass", "fail", "code")
PICTURE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
PICTURE_BRIEF_WORDS = (8, 90)
_FOCUS_RE = re.compile(r"^\d{1,3}% \d{1,3}%$")
HOOK_COVER_WORDS, HOOK_SUB_WORDS = 8, 12

_WORD_RE = re.compile(r"\{\{[^}]+\}\}|[A-Za-z0-9’'&%₹.-]+")
_TOKEN_RE = re.compile(r"\{\{[^}]+\}\}")
COMPARE_VALUE_MAX_CHARS = 12
_ALLOWED_NUMBER_RE = re.compile(  # clock times, the year, "24 hours", and a calendar date ("12 Dec", "Dec 12")
    r"\b\d{1,2}(?::\d{2})?\s?(?:am|pm)\b|\b(?:19[5-9]\d|20[0-3]\d)\b|\b24 hours\b"
    r"|\b\d{1,2}(?:st|nd|rd|th)?\s(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\b"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\s\d{1,2}\b", re.I)
_TYPED_NUMBER_RE = re.compile(r"(?<![\w.])\d{2,}(?![\w])")
_WMV_FIRST_RE = re.compile(r"^\s*(wmv\b|where'?s my vibe|wheresmyvibe)", re.I)
_OPEN_APP_RE = re.compile(r"(?<!maps\s)\bapp\b", re.I)


def word_count(text: Any) -> int:
    return sum(1 for w in _WORD_RE.findall(str(text or "")) if re.search(r"[A-Za-z0-9{]", w))


class _Check:
    """Collects problems while walking the spec; `text` also remembers the copy for the brand-rule pass."""

    def __init__(self) -> None:
        self.problems: list[str] = []
        self.copy: list[tuple[str, str]] = []

    def err(self, path: str, message: str) -> None:
        self.problems.append(f"{path}: {message}")

    def text(self, path: str, value: Any, limit: int | None = None, required: bool = True, low: int = 0) -> None:
        if value in (None, ""):
            if required:
                self.err(path, "required")
            return
        if not isinstance(value, str):
            self.err(path, "must be a string")
            return
        words = word_count(value)
        if limit and words > limit:
            self.err(path, f"{words} words; the limit is {limit}")
        if low and words < low:
            self.err(path, f"{words} words; the minimum is {low}")
        self.copy.append((path, value))

    def items(self, path: str, value: Any, low: int, high: int) -> list:
        if not isinstance(value, list):
            self.err(path, "must be a list")
            return []
        if not low <= len(value) <= high:
            self.err(path, f"{len(value)} entries; need {low}-{high}")
        return value


def validate(spec: Any, city: str | None = None) -> list[str]:
    """The problems with a carousel spec (empty list = valid). `city` additionally pins spec.city."""
    if not isinstance(spec, dict):
        return ["$: the spec must be a JSON object"]
    check = _Check()
    _top_level(check, spec, city)
    _hooks(check, spec.get("hooks"))
    matched = _match(check, spec)
    _slides(check, spec.get("slides"), matched)
    if matched:
        _pictures(check, spec)
    _extras(check, spec)
    _brand_rules(check)
    return check.problems


def is_valid(spec: Any, city: str | None = None) -> bool:
    return not validate(spec, city)


def report(spec: Any, city: str | None = None) -> dict:
    """The validation report stored with a script version: {"ok", "problems", "kind"}."""
    problems = validate(spec, city)
    return {"kind": "carousel", "ok": not problems, "passed": not problems, "problems": problems}


def _top_level(check: _Check, spec: dict, city: str | None) -> None:
    for key in REQUIRED:
        if key not in spec:
            check.err(f"$.{key}", "required field missing")
    sid, series = spec.get("id"), spec.get("series")
    match = ID_RE.match(sid) if isinstance(sid, str) else None
    if isinstance(sid, str) and not match:
        check.err("$.id", f'"{sid}" must be series letter + 2 digits + slug, e.g. "a01-busiest-night"')
    if series is not None and not (isinstance(series, str) and re.fullmatch(r"[A-IX]", series)):
        check.err("$.series", f'"{series}" must be one letter A-I (or X)')
    elif match and isinstance(series, str) and match.group(1) != series.lower():
        check.err("$.id", f'id starts with "{match.group(1)}" but series is "{series}"')
    if spec.get("city") not in CITIES:
        check.err("$.city", f'"{spec.get("city")}" must be dubai or bangalore')
    elif city and spec["city"] != city:
        check.err("$.city", f'"{spec["city"]}" does not match the script city "{city}"')
    if not isinstance(spec.get("title"), str) or not spec["title"].strip():
        check.err("$.title", "must be a non-empty string")
    _choice(check, spec, "angle", ANGLES, "exactly one of A1-A12, not A3")
    _choice(check, spec, "pillar", PILLARS, "one of the behavioural pillars")
    _choice(check, spec, "shape", SHAPES, " | ".join(SHAPES))
    _choice(check, spec, "mechanic", MECHANICS, " | ".join(MECHANICS))
    persona = spec.get("persona")
    if persona is not None and not isinstance(persona, str):
        check.err("$.persona", "must be a string or null")
    styles = spec.get("styles")
    if styles is not None:
        if not isinstance(styles, list) or len(styles) != 2:
            check.err("$.styles", "must be [primary, alternate] (exactly 2)")
        else:
            for i, style in enumerate(styles):
                if not (isinstance(style, str) and STYLE_RE.match(style)):
                    check.err(f"$.styles[{i}]", f'"{style}" is not a style or design slug')
            if styles[0] == styles[1]:
                check.err("$.styles", "primary and alternate must differ")
    if "date_bound" in spec and not isinstance(spec["date_bound"], bool):
        check.err("$.date_bound", "must be true or false")


def _choice(check: _Check, spec: dict, key: str, allowed: tuple[str, ...], hint: str) -> None:
    if key in spec and spec[key] not in allowed:
        check.err(f"$.{key}", f'"{spec[key]}" must be {hint}' if key in ("angle", "pillar") else
                  f'"{spec[key]}" must be one of {hint}')


def _hooks(check: _Check, hooks: Any) -> None:
    if hooks is None:
        return
    if not isinstance(hooks, list) or len(hooks) != 3:
        check.err("$.hooks", "exactly 3 hooks required")
        return
    ids = [h.get("id") if isinstance(h, dict) else None for h in hooks]
    if ids != ["a", "b", "c"]:
        check.err("$.hooks", f'hook ids must be "a", "b", "c" in order (got {ids})')
    types = [h.get("type") if isinstance(h, dict) else None for h in hooks]
    if len(set(types)) != 3:
        check.err("$.hooks", f"hook types must all differ (got {types})")
    for i, hook in enumerate(hooks):
        _hook(check, f"$.hooks[{i}]", hook)


def _hook(check: _Check, path: str, hook: Any) -> None:
    if not isinstance(hook, dict):
        check.err(path, "must be an object")
        return
    if hook.get("type") not in HOOK_TYPES:
        check.err(f"{path}.type", f'"{hook.get("type")}" must be one of {" | ".join(HOOK_TYPES)}')
    cover = hook.get("cover")
    check.text(f"{path}.cover", cover, HOOK_COVER_WORDS)
    if isinstance(cover, str) and _WMV_FIRST_RE.match(cover):
        check.err(f"{path}.cover", "WMV is never the first thing on the cover")
    if hook.get("sub") is not None:
        check.text(f"{path}.sub", hook["sub"], HOOK_SUB_WORDS)


def is_matched(spec: Any) -> bool:
    return isinstance(spec, dict) and isinstance(spec.get("match"), dict)


def picture_keys(spec: Any) -> list[str]:
    """The image keys a matched spec's panels use (match/<id>/img/<key>.jpg), in first-use order."""
    keys: list[str] = []
    for slide in spec.get("slides") if isinstance(spec, dict) and isinstance(spec.get("slides"), list) else []:
        panels = slide.get("panels") if isinstance(slide, dict) else None
        for item in panels.get("items") if isinstance(panels, dict) and isinstance(panels.get("items"), list) else []:
            found = re.search(r"/img/([^/]+)\.jpg$", str(item.get("image") or "")) if isinstance(item, dict) else None
            if found and found.group(1) not in keys:
                keys.append(found.group(1))
    return keys


def _match(check: _Check, spec: dict) -> bool:
    """Check the top-level `match` block; True when the spec is a matched carousel."""
    match = spec.get("match")
    if match is None:
        return False
    if not isinstance(match, dict):
        check.err("$.match", 'must be an object { "ref": "<shortcode>" }')
        return False
    if not isinstance(match.get("ref"), str) or not match["ref"]:
        check.err("$.match.ref", "required: the reference post or reel shortcode")
    if match.get("carried_by") is not None and match["carried_by"] not in CARRIED_BY:
        check.err("$.match.carried_by", f"must be one of {' | '.join(CARRIED_BY)}")
    return True


def _pictures(check: _Check, spec: dict) -> None:
    """`match.pictures`: one brief per generated picture, every panel picture covered, and the count under the cap."""
    match = spec["match"]
    briefs = match.get("pictures")
    used = picture_keys(spec)
    if match.get("carried_by") == "pictures":
        if not used:
            check.err("$.slides", 'a picture-led carousel needs "panels" on its slides (the pictures are the point)')
        if not isinstance(briefs, dict) or not briefs:
            check.err("$.match.pictures", "required: one image brief per picture key")
    if briefs is None:
        return
    if not isinstance(briefs, dict):
        check.err("$.match.pictures", "must be an object of key -> brief")
        return
    if len(briefs) > config.WMV_IMAGE_CAP:
        check.err("$.match.pictures", f"{len(briefs)} pictures; the limit is {config.WMV_IMAGE_CAP} (reuse a picture across slides)")
    for key, brief in briefs.items():
        if not PICTURE_KEY_RE.match(str(key)):
            check.err(f"$.match.pictures.{key}", "the key must be lowercase letters, digits and hyphens")
        words = word_count(brief) if isinstance(brief, str) else 0
        if not PICTURE_BRIEF_WORDS[0] <= words <= PICTURE_BRIEF_WORDS[1]:
            check.err(f"$.match.pictures.{key}", f"{words} words; a brief has {PICTURE_BRIEF_WORDS[0]}-{PICTURE_BRIEF_WORDS[1]}")
    for key in used:
        if key not in briefs:
            check.err(f"$.match.pictures.{key}", "a panel uses this picture but it has no brief")
    for key in briefs:
        if key not in used:
            check.err(f"$.match.pictures.{key}", "no panel uses this picture")


def _slides(check: _Check, slides: Any, matched: bool = False) -> None:
    if slides is None:
        return
    if not isinstance(slides, list):
        check.err("$.slides", "must be a list")
        return
    n = len(slides)
    low, high = MATCH_SLIDE_COUNT if matched else SLIDE_COUNT
    if not low <= n <= high:
        check.err("$.slides", f"{n} slides; {'matched ' if matched else ''}carousels have {low}-{high} slides")
    layouts = [s.get("layout") if isinstance(s, dict) else None for s in slides]
    if n >= 2 and matched:  # the reference's plan: only the ends are fixed
        if layouts[0] != "cover":
            check.err("$.slides[0].layout", f'slide 1 must be "cover" (got "{layouts[0]}")')
        if layouts[n - 1] != "close":
            check.err(f"$.slides[{n - 1}].layout", f'last slide must be "close" (got "{layouts[n - 1]}")')
    elif n >= 2:
        _order(check, layouts)
    for i, slide in enumerate(slides):
        _slide(check, f"$.slides[{i}]", slide)


def _order(check: _Check, layouts: list) -> None:
    n = len(layouts)
    if layouts[0] != "cover":
        check.err("$.slides[0].layout", f'slide 1 must be "cover" (got "{layouts[0]}")')
    if layouts[1] != "stake":
        check.err("$.slides[1].layout", f'slide 2 must be "stake" (got "{layouts[1]}")')
    if layouts[n - 2] != "recap":
        check.err(f"$.slides[{n - 2}].layout", f'second-to-last slide must be "recap" (got "{layouts[n - 2]}")')
    if layouts[n - 1] != "close":
        check.err(f"$.slides[{n - 1}].layout", f'last slide must be "close" (got "{layouts[n - 1]}")')
    body = layouts[2:n - 2]
    if not BODY_COUNT[0] <= len(body) <= BODY_COUNT[1]:
        check.err("$.slides", f"{len(body)} body slides; need {BODY_COUNT[0]}-{BODY_COUNT[1]} between stake and recap")
    for j, layout in enumerate(body, 2):
        if layout not in BODY_LAYOUTS:
            check.err(f"$.slides[{j}].layout", f'"{layout}" is not a body layout ({", ".join(BODY_LAYOUTS)})')


def _slide(check: _Check, path: str, slide: Any) -> None:
    if not isinstance(slide, dict):
        check.err(path, "must be an object")
        return
    layout = slide.get("layout")
    if layout not in LAYOUTS:
        check.err(f"{path}.layout", f'unknown layout "{layout}" (use {", ".join(LAYOUTS)})')
        return
    if "loop" in slide:
        if layout in ("recap", "close"):
            check.err(f"{path}.loop", f"omit loop on {layout}")
        else:
            check.text(f"{path}.loop", slide["loop"], 8)
    _LAYOUT_RULES[layout](check, path, slide)
    if "panels" in slide:
        _panels(check, f"{path}.panels", slide["panels"])


def _panels(check: _Check, path: str, panels: Any) -> None:
    """Picture panels (SPEC.md, "Picture panels and matched carousels"): a grid of pictures, the words laid over them."""
    if not isinstance(panels, dict) or panels.get("grid") not in PANEL_GRIDS:
        check.err(f"{path}.grid", f"must be {' | '.join(PANEL_GRIDS)}")
        return
    want = PANEL_GRIDS[panels["grid"]]
    if panels.get("badge") is not None:
        check.text(f"{path}.badge", panels["badge"], 2)
    for j, item in enumerate(check.items(f"{path}.items", panels.get("items"), want, want)):
        _panel_item(check, f"{path}.items[{j}]", item)


def _panel_item(check: _Check, q: str, item: Any) -> None:
    if not isinstance(item, dict):
        check.err(q, "must be an object")
        return
    image = item.get("image")
    if not isinstance(image, str) or not re.fullmatch(r"[A-Za-z0-9_./-]+\.(?:jpg|jpeg|png)", image) or ".." in image:
        check.err(f"{q}.image", "required: a picture path inside carousels/, e.g. match/<id>/img/<key>.jpg")
    if item.get("label") is not None:
        check.text(f"{q}.label", item["label"], 8)
    banner = item.get("banner")
    if banner is not None:
        banner = banner if isinstance(banner, dict) else {}
        check.text(f"{q}.banner.text", banner.get("text"), 4)
        check.text(f"{q}.banner.sub", banner.get("sub"), 6, required=False)
        if banner.get("tone") is not None and banner["tone"] not in BANNER_TONES:
            check.err(f"{q}.banner.tone", "must be pass | fail | code")
    stars = item.get("stars")
    if stars is not None and not (isinstance(stars, int) and not isinstance(stars, bool) and 1 <= stars <= 5):
        check.err(f"{q}.stars", "must be a whole number 1-5")
    bar = item.get("bar")
    if bar is not None:
        bar = bar if isinstance(bar, dict) else {}
        pct = bar.get("pct")
        if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not 0 <= pct <= 100:
            check.err(f"{q}.bar.pct", "must be a number 0-100")
        check.text(f"{q}.bar.text", bar.get("text"), 5)
        check.text(f"{q}.bar.tip", bar.get("tip"), 10, required=False)
    if item.get("bubbles") is not None:
        for k, bubble in enumerate(check.items(f"{q}.bubbles", item["bubbles"], 1, 4)):
            check.text(f"{q}.bubbles[{k}].text", bubble.get("text") if isinstance(bubble, dict) else None, 8)
    if item.get("focus") is not None and not (isinstance(item["focus"], str) and _FOCUS_RE.match(item["focus"])):
        check.err(f"{q}.focus", 'must look like "50% 30%"')
    stat = item.get("stat")
    if stat is not None:
        stat = stat if isinstance(stat, dict) else {}
        check.text(f"{q}.stat.value", stat.get("value"), 3)
        check.text(f"{q}.stat.label", stat.get("label"), 5)
    if item.get("pins") is not None:
        for k, pin in enumerate(check.items(f"{q}.pins", item["pins"], 1, 12)):
            pin = pin if isinstance(pin, dict) else {}
            check.text(f"{q}.pins[{k}].name", pin.get("name"))
            for axis in ("x", "y"):
                value = pin.get(axis)
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
                    check.err(f"{q}.pins[{k}].{axis}", "must be a number 0-100 (percent of the panel)")


def _rule_cover(check: _Check, path: str, s: dict) -> None:
    visual = s.get("visual")
    if visual is not None and (not isinstance(visual, dict) or visual.get("kind") not in
                               ("number", "chat", "still", "map", "cards", "type")):
        check.err(f"{path}.visual.kind", "must be one of number | chat | still | map | cards | type")


def _rule_stake(check: _Check, path: str, s: dict) -> None:
    check.text(f"{path}.headline", s.get("headline"), 9, low=3)
    if isinstance(s.get("headline"), str) and _WMV_FIRST_RE.match(s["headline"]):
        check.err(f"{path}.headline", "WMV is never the first thing on the stake slide")
    check.text(f"{path}.body", s.get("body"), 25)


def _rule_stat(check: _Check, path: str, s: dict) -> None:
    check.text(f"{path}.kicker", s.get("kicker"), 4)
    check.text(f"{path}.value", s.get("value"), 3)
    check.text(f"{path}.label", s.get("label"), 8)
    check.text(f"{path}.body", s.get("body"), 25, required=False)


def _rule_list(check: _Check, path: str, s: dict) -> None:
    check.text(f"{path}.headline", s.get("headline"), 7)
    for j, item in enumerate(check.items(f"{path}.items", s.get("items"), 3, 6)):
        item = item if isinstance(item, dict) else {}
        check.text(f"{path}.items[{j}].title", item.get("title"), 6)
        check.text(f"{path}.items[{j}].meta", item.get("meta"), 8, required=False)
    columns = s.get("columns")
    if columns is not None:  # table form: 2-5 headers and one cell per column after the first on every row
        if not (isinstance(columns, list) and 2 <= len(columns) <= 5):
            check.err(f"{path}.columns", "table form needs 2-5 column headers")
        else:
            for k, column in enumerate(columns):
                check.text(f"{path}.columns[{k}]", column, 2)
            for j, item in enumerate(s.get("items") if isinstance(s.get("items"), list) else []):
                cells = item.get("cells") if isinstance(item, dict) else None
                if not isinstance(cells, list) or len(cells) != len(columns) - 1:
                    check.err(f"{path}.items[{j}].cells", f"need {len(columns) - 1} cells (one per column after the first)")
                    continue
                for k, cell in enumerate(cells):
                    check.text(f"{path}.items[{j}].cells[{k}]", cell, 3)
    check.text(f"{path}.note", s.get("note"), 8, required=False)
    check.text(f"{path}.body", s.get("body"), 25, required=False)


def _rule_chat(check: _Check, path: str, s: dict) -> None:
    check.text(f"{path}.headline", s.get("headline"), 7, required=False)
    check.text(f"{path}.sub", s.get("sub"), 8, required=False)
    for j, msg in enumerate(check.items(f"{path}.messages", s.get("messages"), 1, 6)):
        msg = msg if isinstance(msg, dict) else {}
        sender = str(msg.get("from") or "")
        if sender not in ("them", "me") and not sender.startswith("group:"):
            check.err(f"{path}.messages[{j}].from", 'must be "them", "me" or "group:<Name>"')
        if not (msg.get("typing") is True and not msg.get("text")):
            check.text(f"{path}.messages[{j}].text", msg.get("text"), 12)
    check.text(f"{path}.body", s.get("body"), 25, required=False)


def _rule_card(check: _Check, path: str, s: dict) -> None:
    check.text(f"{path}.headline", s.get("headline"), 7, required=False)
    for j, event in enumerate(check.items(f"{path}.events", s.get("events"), 1, 3)):
        event = event if isinstance(event, dict) else {}
        for field in ("title", "venue", "area", "time", "category"):
            if not event.get(field):
                check.err(f"{path}.events[{j}].{field}", "required")


def _rule_map(check: _Check, path: str, s: dict) -> None:
    check.text(f"{path}.headline", s.get("headline"), 7)
    for j, area in enumerate(check.items(f"{path}.areas", s.get("areas"), 2, 5)):
        area = area if isinstance(area, dict) else {}
        check.text(f"{path}.areas[{j}].name", area.get("name"))
        check.text(f"{path}.areas[{j}].note", area.get("note"), 6, required=False)
    check.text(f"{path}.body", s.get("body"), 25, required=False)


def _rule_story(check: _Check, path: str, s: dict) -> None:
    check.text(f"{path}.headline", s.get("headline"), 7)
    check.text(f"{path}.body", s.get("body"), 18, required=False)
    if not s.get("clip"):
        check.err(f"{path}.clip", "required (a footage-index clip id)")


def _rule_compare(check: _Check, path: str, s: dict) -> None:
    check.text(f"{path}.headline", s.get("headline"), 7, required=False)
    for side in ("left", "right"):
        part = s.get(side)
        if not isinstance(part, dict):
            check.err(f"{path}.{side}", "required object { label, value?, note }")
            continue
        check.text(f"{path}.{side}.label", part.get("label"), 4)
        check.text(f"{path}.{side}.value", part.get("value"), 3, required=False)
        value = part.get("value")
        # The value is set large in half the slide's width: past 12 characters it no longer fits in several designs.
        if isinstance(value, str) and "{{" not in value and len(value) > COMPARE_VALUE_MAX_CHARS:
            check.err(f"{path}.{side}.value", f"at most {COMPARE_VALUE_MAX_CHARS} characters (it is set very large)")
        check.text(f"{path}.{side}.note", part.get("note"), 10)


def _rule_mythfact(check: _Check, path: str, s: dict) -> None:
    check.text(f"{path}.myth", s.get("myth"), 10)
    if s.get("verdict") not in VERDICTS:
        check.err(f"{path}.verdict", 'must be "Myth", "Fact" or "Half true"')
    check.text(f"{path}.fact", s.get("fact"), 25)


def _rule_poll(check: _Check, path: str, s: dict) -> None:
    check.text(f"{path}.question", s.get("question"), 8)
    for j, option in enumerate(check.items(f"{path}.options", s.get("options"), 2, 3)):
        option = option if isinstance(option, dict) else {}
        if option.get("key") not in ("A", "B", "C"):
            check.err(f"{path}.options[{j}].key", 'must be "A", "B" or "C"')
        check.text(f"{path}.options[{j}].text", option.get("text"), 6)


def _rule_type(check: _Check, path: str, s: dict) -> None:
    check.text(f"{path}.headline", s.get("headline"), 9)
    check.text(f"{path}.body", s.get("body"), 25, required=False)


def _rule_recap(check: _Check, path: str, s: dict) -> None:
    check.text(f"{path}.headline", s.get("headline"), 6)
    if s.get("items") is not None and s.get("answer") is not None:
        check.err(path, 'use "items" or "answer", not both')
    if s.get("items") is not None:
        for j, item in enumerate(check.items(f"{path}.items", s["items"], 3, 6)):
            item = item if isinstance(item, dict) else {}
            check.text(f"{path}.items[{j}].title", item.get("title"), 6)
            check.text(f"{path}.items[{j}].meta", item.get("meta"), 8, required=False)
    else:
        check.text(f"{path}.answer", s.get("answer"), 12)


def _rule_close(check: _Check, path: str, s: dict) -> None:
    check.text(f"{path}.payoff", s.get("payoff"), 7)
    ask = s.get("ask") if isinstance(s.get("ask"), dict) else {}
    if ask.get("type") not in ASK_TYPES:
        check.err(f"{path}.ask.type", 'must be "save", "send" or "comment"')
    check.text(f"{path}.ask.text", ask.get("text"), 10)
    if isinstance(s.get("payoff"), str) and re.search(r"tonight is allowed", s["payoff"], re.I):
        check.err(f"{path}.payoff", 'the kit adds "Tonight is allowed." itself; do not repeat it')


_LAYOUT_RULES = {"cover": _rule_cover, "stake": _rule_stake, "stat": _rule_stat, "list": _rule_list, "chat": _rule_chat,
                 "card": _rule_card, "map": _rule_map, "story": _rule_story, "compare": _rule_compare,
                 "mythfact": _rule_mythfact, "poll": _rule_poll, "type": _rule_type, "recap": _rule_recap,
                 "close": _rule_close}


def _extras(check: _Check, spec: dict) -> None:
    check.text("$.caption", spec.get("caption"))
    tags = spec.get("hashtags")
    if isinstance(tags, list):
        if not 3 <= len(tags) <= 5:
            check.err("$.hashtags", f"{len(tags)} hashtags; need 3-5")
        for i, tag in enumerate(tags):
            if not (isinstance(tag, str) and HASHTAG_RE.match(tag)):
                check.err(f"$.hashtags[{i}]", f'"{tag}" must be lowercase letters or digits, no "#"')
    elif "hashtags" in spec:
        check.err("$.hashtags", "must be a list")
    alt, slides = spec.get("alt"), spec.get("slides")
    if isinstance(alt, list):
        if isinstance(slides, list) and len(alt) != len(slides):
            check.err("$.alt", f"{len(alt)} alt texts for {len(slides)} slides (one per slide)")
    elif "alt" in spec:
        check.err("$.alt", "must be a list")


def _brand_rules(check: _Check) -> None:
    """The WMV copy rules, applied to every piece of slide, hook and caption text collected above."""
    seen: set[str] = set()
    for path, text in check.copy:
        for message in _copy_problems(text):
            line = f"{path}: {message}"
            if line not in seen:
                seen.add(line)
                check.problems.append(line)


def _copy_problems(text: str) -> list[str]:
    out = [message for _name, pattern, message in guardrails.WORD_RULES if pattern.search(text)]
    out += [f'names {name}; say "ticket platforms", "social sites" or "your maps app"'
            for name, pattern in guardrails._BRAND_PATTERNS if pattern.search(text)]  # noqa: SLF001
    if guardrails.EMOJI_RE.search(text):
        out.append("no emojis")
    if _OPEN_APP_RE.search(text):
        out.append('WMV is not "an app": say "the site" or wheresmyvibe.com ("your maps app" is fine)')
    bare = _ALLOWED_NUMBER_RE.sub(" ", _TOKEN_RE.sub(" ", text))
    if _TYPED_NUMBER_RE.search(bare):
        out.append("typed number of two digits or more; use a {{fact.token}} or write it as words")
    return out
