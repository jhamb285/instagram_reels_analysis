"""Write a carousel spec (SPEC.md) for an idea and a city: the `carousel_script` job.

Same shape as writer.py: build a prompt (the idea, the brand and the condensed playbook shipped in
carousel_playbook.md, because the server has no copy of the Mac's skill folder), ask the model, validate with
carousel_spec.validate and, on problems, ask once more with the problems fed back. The last attempt is stored
either way, as a new script version with the validation report; the status is `in_review`.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import brand, carousel_spec, carousel_sync, config, idea_jobs, ideas_store, live_events, look, store, writer
from .db import WMVDB
from .gemini import GeminiLike, estimate_cost_usd, get_gemini, parse_json_object

log = logging.getLogger("wmv.carousel_writer")

PLAYBOOK = Path(__file__).with_name("carousel_playbook.md").read_text(encoding="utf-8").strip()
MAX_ATTEMPTS = 2  # one try plus one retry with the validator's problems
MAX_OUTPUT_TOKENS = 12_000
CITY_LABEL = writer.CITY_LABEL


class CarouselError(ValueError):
    """The spec could not be produced (no idea, unparseable answer after the retry)."""

    code = "carousel_failed"


@dataclass
class CarouselInput:
    idea_block: str
    city: str
    studio_id: str
    series: str
    notes: str | None = None
    previous: dict | None = None
    source_block: str = ""
    match_block: str = ""  # set when the idea keeps its reference post's format (see _match_parts)
    match_ref: str = ""  # the reference's shortcode, when its look sheet steers the script (see look.py)
    carried_by: str = ""  # the look sheet's verdict: pictures | design | data | words
    pictures: list = field(default_factory=list)  # the reference's slides, shown to the model with the prompt


@dataclass
class CarouselResult:
    spec: dict
    problems: list[str]
    attempts: int
    model: str
    cost_usd: float
    history: list[list[str]] = field(default_factory=list)


def build_prompt(inp: CarouselInput, problems: list[str] | None = None, last_text: str | None = None) -> str:
    city = CITY_LABEL.get(inp.city, "Dubai")
    parts = [
        "You are a senior social copywriter. You write one Instagram carousel for WMV (Where's My Vibe) as a single "
        "JSON spec for the wmv-hyperframes carousel kit.",
        "",
        "## Idea to turn into a carousel",
        inp.idea_block,
        "",
        inp.source_block,
        "",
        f"## What is being promoted (WMV)\n{brand.PRODUCT}\nLink: {brand.SITE} (the kit adds it to the close slide).",
        "",
        PLAYBOOK,
        "",
        inp.match_block,
        "",
        "## Task",
        f"Write the spec for {city}. Write it for {city} on its own; do not write a generic version.",
        f'The spec\'s "id" MUST be `{inp.studio_id}`, "series" MUST be "{inp.series}" and "city" MUST be "{inp.city}".',
        "Use the idea's hook lines as raw material only; write three NEW cover hooks of three different types that "
        "follow the cover rules. Pick the shape, mechanic, angle, pillar and styles that fit the idea.",
        (idea_jobs.PICTURES_SHOWN if inp.pictures else ""),
        "Do not type any number of two or more digits (no tokens either unless the idea notes give the exact key).",
        (f"Notes for this rewrite: {inp.notes}" if inp.notes else ""),
        ("This is a REWRITE. Make it materially better, keep the id. Previous version:\n"
         + json.dumps(inp.previous, ensure_ascii=False)) if inp.previous else "",
        ("Your last answer failed these checks. Fix every one and return the whole spec again:\n- "
         + "\n- ".join(problems)) if problems else "",
        ("Your last answer was:\n" + last_text[:6000]) if problems and last_text else "",
        "Return ONLY the JSON object, no commentary and no code fences.",
    ]
    return "\n".join(p for p in parts if p != "")


def _tags(raw: Any) -> list[str]:
    tags = [re.sub(r"[^a-z0-9_]", "", str(t).lstrip("#").lower()) for t in raw] if isinstance(raw, list) else []
    return [t for t in tags if t][:5]


_FACT_KEY_RE = re.compile(r"^[a-z_]+(\.[a-z0-9_]+)+$")


_REEL_TOKEN_RE = re.compile(r"\{\{\s*city(?:_([a-z_]+))?\s*\}\}")
_DOTTED_TOKEN_RE = re.compile(r"\{\{\s*([a-z_]+(?:\.[a-z0-9_]+)+)\s*\}\}")
# Reel scripts write {{city_venues_scanned}}; the carousel kit's facts sheet calls the same count dubai.venues_scanned.
_REEL_FACT_NAMES = {"weekend_events": "weekend"}


def _kit_tokens(value, city: str):
    """Rewrite reel-style tokens into the kit's: {{city}} becomes the city's name, {{city_x}} becomes {{<city>.x}}."""
    if isinstance(value, dict):
        return {k: _kit_tokens(v, city) for k, v in value.items()}
    if isinstance(value, list):
        return [_kit_tokens(v, city) for v in value]
    if not isinstance(value, str):
        return value

    def swap(match: re.Match) -> str:
        name = match.group(1)
        if not name:
            return city.title()
        return "{{" + f"{city}.{_REEL_FACT_NAMES.get(name, name)}" + "}}"
    return _REEL_TOKEN_RE.sub(swap, value)


def normalise(raw: dict, inp: CarouselInput) -> dict:
    """Pin the fields the server owns (id, series, city) and default the optional lists, so the validator
    only judges what the model actually wrote."""
    spec = dict(raw)
    spec.update(id=inp.studio_id, series=inp.series, city=inp.city)
    spec["hashtags"] = _tags(spec.get("hashtags"))
    for key in ("facts_used", "media"):
        spec[key] = spec[key] if isinstance(spec.get(key), list) else []
    # facts_used lists fact keys (dubai.insights.x); a sentence describing a source is not one and fails the kit's lint.
    spec["facts_used"] = [f for f in spec["facts_used"] if isinstance(f, str) and _FACT_KEY_RE.match(f)]
    spec = _kit_tokens(spec, inp.city)
    for slide in spec.get("slides") if isinstance(spec.get("slides"), list) else []:
        visual = slide.get("visual") if isinstance(slide, dict) else None
        # A still cover needs a footage clip and its handle; without them the kit's lint fails, so fall back to type.
        if isinstance(visual, dict) and visual.get("kind") == "still" and not (visual.get("clip") or visual.get("image")):
            visual["kind"] = "type"
    used = sorted({m for m in _DOTTED_TOKEN_RE.findall(json.dumps(spec.get("slides") or []) + json.dumps(spec.get("hooks") or []))})
    spec["facts_used"] = sorted(set(spec["facts_used"]) | set(used))
    spec.setdefault("persona", None)
    spec.setdefault("date_bound", False)
    if inp.match_ref and inp.carried_by in MATCHED_PLANS:  # the server owns which reference and what carries it
        given = spec.get("match") if isinstance(spec.get("match"), dict) else {}
        spec["match"] = {**given, "ref": inp.match_ref, "carried_by": inp.carried_by}
        if inp.carried_by == "pictures":
            spec["styles"] = [PICTURE_DESIGN, next((s for s in spec.get("styles") or [] if s != PICTURE_DESIGN), "type-led")]
    slides = spec.get("slides")
    if isinstance(slides, list) and not isinstance(spec.get("alt"), list):
        spec["alt"] = []
    return spec


def parse_spec(text: str, inp: CarouselInput) -> dict:
    try:
        return normalise(parse_json_object(text), inp)
    except (ValueError, json.JSONDecodeError) as e:
        raise CarouselError(f"The model's answer was not a JSON spec: {e}") from e


def generate_spec(inp: CarouselInput, gemini: GeminiLike | None = None) -> CarouselResult:
    """Ask for the spec, validate, retry once with the problems. The last attempt is returned either way."""
    gemini = gemini or get_gemini()
    problems: list[str] | None = None
    last_text, model, cost = None, "", 0.0
    history: list[list[str]] = []
    result: CarouselResult | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        prompt = build_prompt(inp, problems, last_text)
        answer = look.ask(gemini, prompt, None, "wmv_carousel", inp.pictures, temperature=0.8 if attempt == 1 else 0.5,
                          max_output_tokens=MAX_OUTPUT_TOKENS)
        model = answer.usage.model or model
        cost += estimate_cost_usd(answer.usage.prompt_tokens or len(prompt) // 4,
                                  answer.usage.output_tokens or len(answer.text) // 4)
        last_text = answer.text
        try:
            spec = parse_spec(answer.text, inp)
        except CarouselError as e:  # keep the earlier parsable attempt, if any, and ask again
            problems = [str(e)]
            history.append(problems)
            continue
        problems = carousel_spec.validate(spec, inp.city)
        history.append(problems)
        result = CarouselResult(spec, problems, attempt, model, cost, history)
        if not problems:
            break
        log.warning("wmv_carousel attempt %s had %s problem(s): %s", attempt, len(problems), problems[:3])
    if result is None:
        raise CarouselError(f"Could not parse a carousel spec after {MAX_ATTEMPTS} attempts: {problems[0] if problems else ''}")
    result.attempts, result.cost_usd, result.model = len(history), cost, model
    return result


# ── Job ──

def _source_block(db: WMVDB, idea: dict) -> str:
    """The reference's transferable pattern (structure only), when the idea came from a reel."""
    ref = store.get_ref(db, int(idea["ref_id"])) if idea.get("ref_id") else None
    pattern = ((ref or {}).get("blueprint") or {}).get("transferablePattern") or {}
    if not pattern:
        return ""
    why = "; ".join(pattern.get("whyItWorks") or [])
    return ("## Pattern that worked in a reference reel (structure only: never reuse its wording, story, numbers "
            f"or brand)\nPattern: {pattern.get('summary', '')}\nWhy it works: {why}")


# What each look is, so a format-faithful script can name the design closest to its reference.
DESIGN_LOOKS = {
    "neon-radar": "neon gig-guide sheet: a coloured band per day, slanted column tabs, dense event tables, a retro TV cover",
    "night-flyer": "two-ink gig poster on cream paper, halftone photos",
    "cream-editorial": "calm cream magazine page, serif type",
    "polaroid-wall": "polaroid photos pinned on a wall",
    "marker-notes": "hand-written marker notes on paper",
    "specimen": "black-and-white specimen grid",
    "venue-bleed": "full-bleed venue photo with type over it",
    "event-cards": "the site's own dark event cards",
    "chat": "a phone chat thread",
    "map": "the site's map with pins",
    "type-led": "big type on near-black",
    "big-number": "one giant number per slide",
}
MATCH_RULES = """## This carousel keeps its reference post's format (the owner asked for a faithful version)
Keep the reference's slide plan, in its order, and map each of its slides to a kit layout:
- a listing or table slide (events by day) -> `list` in table form: `headline` = the day ("Friday"), `time` = the date
  and part ("4 Dec · Part 1"), `columns` = 3 or 4 headers of one or two words, first "Event" and last "Vibe" (WMV's
  category or sub-vibe in place of the reference's own tags; "Venue" and "Time" between them), `items` = 3-6 rows of
  `{"title": event name (6 words or fewer), "cells": [one per column after the first, 3 words or fewer each]}`, rows in time order;
- a featured or recommended slide -> `card` with that one event (title, venue, area, time, category; skip it if the area is unknown).
  Its `category` is the event's category copied exactly from the events list (the part before the slash, e.g.
  "Live Performance"), never the sub-vibe and never a word of your own;
- the kit still needs cover, stake, 3-5 body slides, recap and close. One day may take two slides when it has more than
  six events; with five body slides at most, give the busiest day the second slide.
The stake slide says what the guide is in the reader's words; the recap is one line per day; the cover hooks follow the
cover rules but promise this guide (the city and the dates may be on the cover; a date like "4 Dec" is fine to type).
Set "shape": "guide", "mechanic": "save", "date_bound": true, "facts_used": [] (events are not fact tokens). "styles": the first entry is the design closest to the
reference's look from this list, the second any kit style:
{looks}"""


PICTURE_DESIGN = "panel-grid"  # the one design that draws picture panels
MATCHED_PLANS = ("pictures", "design", "words")  # these keep the reference's own slide plan (top-level "match")

PICTURE_RULES = """## This carousel keeps its reference post's PICTURE format (the owner asked for a faithful version)
The look sheet says the reference is carried by its pictures. Write a picture-led spec; a version made of text slides is a failure.
- Top level `"match": {"ref": "{ref}", "carried_by": "pictures", "pictures": {"<key>": "<brief>", ...}}`.
- One slide per reference slide, in the reference's order (3-20 slides). Slide 1 is `cover`, the last slide is `close`;
  no stake and no recap. Each inside slide uses the layout whose fields say the same thing in words (`compare` for a
  then/now or this/that slide, `type` for one picture with a line), because every other design draws those fields.
- EVERY slide carries `"panels": {"grid": "split-2" | "grid-4" | "full", "badge"?: "vs", "items": [...]}` with the grid the
  look sheet gives for that slide: `split-2` = 2 items (two halves), `grid-4` = 4 items in reading order (narrow poster,
  wide scene, narrow poster, wide scene), `full` = 1 item.
- Each item: `"image": "match/{id}/img/<key>.jpg"` (key: lowercase letters, digits, hyphens) and at most ONE overlay:
  `"label"` (8 words or fewer, a white pill), `"banner": {"text" (4 words or fewer), "sub"? (6 or fewer), "tone": "pass" | "fail" | "code"}`,
  `"bubbles"` (1-4 x `{"text" (8 words or fewer), "from"?: "me"}`), `"bar": {"pct", "text" (5 words or fewer), "tip"?}`
  or `"stat": {"value" (3 words or fewer), "label" (5 or fewer)}`. The kit lays these words over the picture, so they
  stay exact: never ask for words inside a picture, except the logo-like lettering of a poster panel.
- `match.pictures` holds ONE brief per distinct key, at most {cap} keys. Reuse a key wherever the reference repeats a
  picture (a poster panel that sits on every slide is made once). A brief is 25-60 words for an image model: the
  subject, the setting in {city}, the time of day, the camera distance, and the reference's picture style named
  concretely (from the look sheet). Realistic scenes; people small and dressed neutrally; no close-up bodies; no text,
  no logos and no real brand names in a scene. A poster panel in a borrowed style says which lettering to draw, in
  WMV's own words (the "grand theft auto" posters became "grand night out"): never the other brand's name or logo.
- Each picture is a {city} going-out moment locals recognise at a glance; write new jokes, never the reference's.
  Do not name a venue or an event unless the idea notes give it.
- The cover's panels carry the opening line in the reference's shape; hook a is that line, and all three hooks still
  follow the cover rules. The close carries the payoff and the ask, and its own panels block.
- Set "styles": ["panel-grid", "type-led"], "mechanic": "send" or "save", "date_bound": false unless a slide names a
  date. A year may be typed ("Dubai (2013)"). "alt" has one line per slide describing its pictures."""

DESIGN_RULES = """## This carousel keeps its reference post's DESIGN (the owner asked for a faithful version)
The look sheet says the reference is carried by its layout and lettering. Keep its slide plan in its order (3-20
slides, `cover` first, `close` last; no stake or recap needed) and give each slide the kit layout that draws the same
structure. Set top level `"match": {"ref": "{ref}", "carried_by": "design"}`. "styles": the first entry is the design
closest to the reference's look from this list, the second any kit style. When none is close, still pick the nearest
and add `"needs_design": "<one sentence: the layout a new design module would have to draw>"` inside "match".
{looks}"""

WORDS_RULES = """## This carousel keeps its reference post's slide plan (the owner asked for a faithful version)
The look sheet says the reference is carried by its words. Keep its slide count and order (3-20 slides, `cover` first,
`close` last; no stake or recap needed) and the shape of its opening line; every line is new. Set top level
`"match": {"ref": "{ref}", "carried_by": "words"}`."""


def _reel_row(db: WMVDB, idea: dict) -> Any | None:
    """The saved reel or post an idea was made from."""
    edge = db.conn.execute("SELECT e.dst FROM edges e JOIN nodes n ON n.id=e.dst WHERE e.src=? AND e.type='derived_from' "
                           "AND n.type='reel' LIMIT 1", (idea["id"],)).fetchone()
    return db.get_node(int(edge["dst"])) if edge else None


def match_rules(carried_by: str, ref: str, city: str, studio_id: str) -> str:
    """The format rules for what carries the reference. `data` (and a reference nobody could look at) keeps the dated
    event-guide rules; the others keep the reference's own slide plan."""
    looks = "\n".join(f"- {slug}: {desc}" for slug, desc in DESIGN_LOOKS.items())
    rules = {"pictures": PICTURE_RULES, "design": DESIGN_RULES, "words": WORDS_RULES}.get(carried_by, MATCH_RULES)
    return (rules.replace("{looks}", looks).replace("{ref}", ref).replace("{id}", studio_id)
            .replace("{city}", CITY_LABEL.get(city, "Dubai")).replace("{cap}", str(config.WMV_IMAGE_CAP)))


def _match_parts(db: WMVDB, idea: dict, city: str, studio_id: str, gemini: GeminiLike | None = None) -> dict:
    """What a "keep the format" idea adds to the script prompt: {block, ref, carried_by, pictures}. The look sheet
    (look.py) decides the rules; the reference's own slides are shown to the model. All empty for any other idea."""
    empty = {"block": "", "ref": "", "carried_by": "", "pictures": []}
    if not (idea.get("extra") or {}).get("match_reference"):
        return empty
    row = _reel_row(db, idea)
    if row is None:
        return empty
    shortcode = str(idea_jobs.node_meta(row).get("shortcode") or "")
    sheet = look.ensure(db, row, gemini)
    carried = (sheet or {}).get("carried_by", "")
    parts = [idea_jobs.match_source_block(row), look.block(sheet), match_rules(carried, shortcode, city, studio_id)]
    if carried not in MATCHED_PLANS:  # a dated guide (or an unseen reference): the weekend's real events
        parts.append(live_events.events_block(city) or (
            "## Real events\nWMV's event list could not be read just now. Build the guide's structure with day slides that "
            "name categories only (no event or venue names), and say in the caption that the list is on the site."))
    return {"block": "\n\n".join(p for p in parts if p), "ref": shortcode if sheet else "", "carried_by": carried,
            "pictures": look.media_parts(shortcode) if sheet else []}


def _match_block(db: WMVDB, idea: dict, city: str, studio_id: str = "") -> str:
    """The prompt section alone (kept for callers and tests that only need the text)."""
    return _match_parts(db, idea, city, studio_id)["block"]


def _studio_id(db: WMVDB, script_row: Any, idea: dict, previous: dict | None) -> str:
    existing = (previous or {}).get("id")
    if isinstance(existing, str) and carousel_sync.STUDIO_ID_RE.match(existing):
        return existing
    return carousel_sync.new_studio_id(db, idea["title"], idea["number"])


def build_input(db: WMVDB, payload: dict, gemini: GeminiLike | None = None) -> tuple[CarouselInput, dict, dict]:
    """(prompt input, idea, script row as dict) for a carousel_script payload {script_id, idea_id?, city?, notes?}."""
    row = db.conn.execute("SELECT * FROM scripts WHERE id=?", (payload["script_id"],)).fetchone()
    if row is None:
        raise CarouselError(f"Script {payload['script_id']} not found")
    idea_id = payload.get("idea_id") or row["idea_id"]
    node = db.get_node(int(idea_id)) if idea_id else None
    if node is None or node["type"] != "idea":
        raise CarouselError("A carousel script needs an idea")
    idea = ideas_store.to_public(node)
    city = (payload.get("city") or row["city"] or "dubai").lower()
    city = city if city in brand.CITIES else "dubai"
    previous = json.loads(row["draft_json"]) if row["draft_json"] and payload.get("regenerate") else None
    existing = json.loads(row["draft_json"] or "{}")
    studio_id = _studio_id(db, row, idea, existing)
    match = _match_parts(db, idea, city, studio_id, gemini)
    inp = CarouselInput(idea_block=ideas_store.describe(idea), city=city, studio_id=studio_id,
                        series=studio_id[0].upper(), notes=payload.get("notes") or None, previous=previous,
                        source_block=_source_block(db, idea), match_block=match["block"], match_ref=match["ref"],
                        carried_by=match["carried_by"], pictures=match["pictures"])
    return inp, idea, dict(row)


def run_carousel_job(db: WMVDB, payload: dict, gemini: GeminiLike | None = None,
                     progress: Callable[[str], None] = lambda _s: None) -> dict:
    store.ensure_schema(db)
    progress("prompt")
    inp, idea, row = build_input(db, payload, gemini)
    progress("write")
    result = generate_spec(inp, gemini)
    progress("save")
    report = {**carousel_spec.report(result.spec, inp.city), "problems": result.problems, "ok": not result.problems,
              "history": result.history, "model": result.model, "cost_usd": round(result.cost_usd, 6)}
    script_id = int(row["id"])
    version = store.add_script_version(db, script_id, result.spec, report, None, status="in_review")
    if row["city"] != inp.city:
        db.conn.execute("UPDATE scripts SET city=? WHERE id=?", (inp.city, script_id))
        db.conn.commit()
    ideas_store.mark_outputs_stale(db, script_id)
    ideas_store.refresh_stage(db, int(idea["id"]))
    return {"script_id": script_id, "idea_id": idea["id"], "version": version, "studio_id": inp.studio_id,
            "carried_by": inp.carried_by, "pictures": len(carousel_spec.picture_keys(result.spec)),
            "passed": not result.problems, "problems": result.problems, "attempts": result.attempts,
            "cost_usd": result.cost_usd}
