"""WMV script writer: port of Kashify lib/viral/scripts/{script-prompt,script-schema,parse-script,
generate-script}.ts.

Kashify writes a creator's face/faceless reel promoting their product, in their persona's voice.
WMV writes a faceless Vox-style explainer (5–7 voiced lines + 3 hook pre-rolls) in the WMV brand
voice (brand.py replaces the persona; the product block is wheresmyvibe.com).

Input is a blueprint (structure to reuse), an idea node, or a free-text brief, plus optional
angle/persona nodes and a city. Guardrails run after every attempt; failures are fed back
(up to WMV_GUARDRAIL_RETRIES retries) and the last attempt is returned either way.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import brand, config, store
from .db import WMVDB
from .gemini import GeminiLike, estimate_cost_usd, get_gemini, parse_json_object
from .guardrails import TOKEN_RE, banned_phrases_from_source, run_script_guardrails, spoken_words

log = logging.getLogger("wmv.writer")

HOOK_KINDS = {"a": "question", "b": "behaviour_enemy", "c": "in_medias_res_ui"}
CITY_LABEL = {"dubai": "Dubai", "bangalore": "Bangalore"}


class ScriptParseError(ValueError):
    pass


# ── Schema (script-schema.ts, reshaped for vo-scripts.json) ──

def _s(d: str | None = None) -> dict:
    return {"type": "STRING", **({"description": d} if d else {})}


def _hook(d: str) -> dict:
    return {"type": "OBJECT", "description": d, "properties": {
        "say": _s("Exact voiceover line, 14 words max"), "on_screen": _s("Slab text on frame 0, 5 words max"),
        "visual": _s("The UI micro-moment / motion on screen")}, "required": ["say", "on_screen", "visual"]}


def build_script_schema() -> dict:
    line = {"type": "OBJECT", "properties": {
        "say": _s("Exact words voiced and captioned; {{tokens}} for live counts"),
        "on_screen": _s("Slab / on-screen text for this line (5 words max)"),
        "visual": _s("What the motion graphic shows")}, "required": ["say", "on_screen", "visual"]}
    return {"type": "OBJECT", "properties": {
        "conceptTitle": _s("Short working title"),
        "hooks": {"type": "OBJECT", "properties": {
            "a": _hook("Question to the viewer"), "b": _hook("Behaviour or enemy jab"),
            "c": _hook("In medias res / UI micro-moment")}, "required": ["a", "b", "c"]},
        "lines": {"type": "ARRAY", "items": line, "description": "5–7 lines, under 100 spoken words in total"},
        "caption": _s("Instagram caption with line breaks, ending with wheresmyvibe.com"),
        "hashtags": {"type": "ARRAY", "items": _s(), "description": "3–8 hashtags without #"},
        "tokens_used": {"type": "ARRAY", "items": _s(), "description": "Every {{token}} used"},
        "runtime_s": {"type": "NUMBER", "description": "Estimated runtime in seconds"},
        "word_count": {"type": "INTEGER", "description": "Spoken words across lines"},
        "end_card": {"type": "OBJECT", "properties": {"payoff": _s(), "line": _s(), "url": _s()},
                     "required": ["payoff", "line", "url"]},
        "faceless_alternative": _s("How to cut the same script with no voiceover (type and captions only)"),
        "notes": {"type": "ARRAY", "items": _s(), "description": "Production notes / things to double check"},
    }, "required": ["conceptTitle", "hooks", "lines", "caption", "hashtags", "tokens_used", "runtime_s",
                    "word_count", "end_card", "faceless_alternative", "notes"]}


# ── Prompt (script-prompt.ts) ──

def structure_block(bp: dict) -> str:
    tp = bp.get("transferablePattern") or {}
    hook = bp.get("hook") or {}
    audio, overlay = bp.get("audio") or {}, bp.get("textOverlay") or {}
    cta, caption, tags = bp.get("cta") or {}, bp.get("caption") or {}, bp.get("hashtags") or {}
    lines = ["## Structural blueprint to reuse (structure only — never the words)"]
    runtime = f" · original runtime {round(bp['durationSeconds'])}s" if bp.get("durationSeconds") else ""
    lines.append(f"Format: {bp.get('format', 'reel')}{runtime}")
    hook_len = f" (~{hook['durationSeconds']}s)" if hook.get("durationSeconds") else ""
    lines.append(f"Hook type: {hook.get('type', 'other')}{hook_len} — why it works: {hook.get('whyItWorks', '')}")
    lines.append(f"Pattern: {tp.get('summary', '')}")
    if tp.get("structureTemplate"):
        lines.append("Template: " + " → ".join(tp["structureTemplate"]))
    beats = bp.get("beats") or []
    if beats:
        lines.append("Beats (timing · label · purpose):")
        for beat in beats[:14]:
            visual = f" · visual: {beat['visual']}" if beat.get("visual") else ""
            lines.append(f"- {beat['startSeconds']}s–{beat['endSeconds']}s · {beat['label']} · {beat['purpose']}{visual}")
    lines.append(f"Visual approach: {audio.get('type', 'none')} · text overlay {overlay.get('density', 'none')}/"
                 f"{overlay.get('position', 'none')} · pace {audio.get('pace', 'unknown')}")
    lines.append(f"CTA mechanics: {cta.get('type', 'none')} placed {cta.get('placement', 'none')}; caption "
                 f"{caption.get('structure', 'other')}; hashtags {tags.get('pattern', 'none')}")
    if tp.get("adaptationNotes"):
        lines.append("Adaptation notes: " + " | ".join(tp["adaptationNotes"]))
    if tp.get("avoid"):
        lines.append("Do NOT copy from the source: " + "; ".join(tp["avoid"]))
    return "\n".join(lines)


PRODUCT_BLOCK = (f"## What is being promoted (WMV)\n{brand.PRODUCT}\nLink: {brand.SITE} (shown on the end card and at "
                 "the end of the caption; never voiced as a URL mid-script).")
SCRIPT_PLAYBOOK = Path(__file__).with_name("script_playbook.md").read_text(encoding="utf-8").strip()


@dataclass
class WriterInput:
    blueprint: dict | None = None
    source_transcript: str | None = None
    source_caption: str | None = None
    source_username: str | None = None
    source_full_name: str | None = None
    idea_block: str = ""
    brief: str | None = None
    angle_block: str = ""
    persona_block: str = ""
    city: str = "dubai"
    feedback: str | None = None
    regenerate: bool = False
    previous_title: str | None = None
    match_block: str = ""  # the reference reel in full, when the idea keeps its format (idea.extra.match_reference)

    def source_texts(self) -> list[str]:
        hook = (self.blueprint or {}).get("hook", {}).get("verbatim") if self.blueprint else None
        return [t for t in (self.source_transcript, self.source_caption, hook) if t]


MATCH_BRIEF = """## Brief (this script keeps its reference reel's format; these rules replace the usual explainer brief)
Write WMV's version of the reference above as THE SAME VIDEO: same opening device, same beats in the same order and
number, same on-screen text devices, same visual treatment, same pacing and length. The idea block says what each beat
becomes for WMV. Do not add narration, explanation, a product walkthrough or extra scenes.
- lines: one entry per beat of the reference, in order, then ONE last entry for the end card. Each is {say, on_screen,
  visual}. `on_screen` is the text that beat shows, in the reference's own text device (its labels and captions adapted;
  as long as the reference's own). `visual` describes the shot in the reference's visual treatment, concretely enough
  to build: name the borrowed style exactly as the idea's format does, list its fixed elements (for a game look: the
  HUD, minimap, health bar, subtitle text) and what the character is doing. Give each beat's seconds in `visual`.
- `say`: when the reference has no voiceover, every beat's `say` is "" (music only). When it has one, keep it as short
  as the reference's. The last entry (the end card) always has say = the payoff line followed by "Tonight is allowed.";
  it is shown as text, voiced only if the reference is voiced.
- hooks: exactly 3 ALTERNATIVES FOR THE OPENING BEAT (each replaces line 1's text; none is a pre-roll before it):
  a = the idea's first hook, b and c = two more versions of the same device. For each, on_screen = the line plus its
  follow-up label, say = the line itself, visual = the opening shot.
- runtime_s: the reference's length plus about three seconds of end card. word_count: spoken words (0 for music only).
- Tone and jokes: as specific and local as the reference's, about going out in {city}.
- No face on screen: where the reference opens on a person, open on a real-looking shot of the same kind without one
  (hands, a phone, a doorway, the street)."""


def build_script_prompt(inp: WriterInput, feedback: str | None = None) -> str:
    if inp.match_block:
        return _build_match_script_prompt(inp, feedback)
    bp = inp.blueprint
    tokens = brand.tokens()
    city = CITY_LABEL.get(inp.city, "Dubai")
    if bp:
        intro = ("You are a senior short-form scriptwriter. You write ready-to-voice Vox-style explainer scripts for "
                 "WMV (Where's My Vibe): faceless vertical motion graphics with a voiceover and word-by-word captions. "
                 "You reuse the STRUCTURE of a proven post — never its wording, story, examples or footage.")
    else:
        intro = ("You are a senior short-form scriptwriter. You write ready-to-voice Vox-style explainer scripts for "
                 "WMV (Where's My Vibe): faceless vertical motion graphics with a voiceover and word-by-word captions.")
    source_block = ""
    banned: list[str] = []
    if bp:
        source_block = structure_block(bp)
        banned = banned_phrases_from_source((bp.get("hook") or {}).get("verbatim"), inp.source_transcript,
                                            inp.source_caption)
    elif inp.idea_block:
        source_block = "## Idea to develop (from WMV's mind map)\n" + inp.idea_block
    elif inp.brief:
        source_block = "## Brief from Arpit\n" + inp.brief.strip()
    feedback = feedback if feedback is not None else inp.feedback
    parts = [
        intro, "",
        source_block, "",
        inp.angle_block, inp.persona_block,
        brand.brand_markdown(), "",
        SCRIPT_PLAYBOOK, "",
        PRODUCT_BLOCK, "",
        "## Brief",
        "Goal: awareness. The CTA is the end card: payoff → \"Tonight is allowed.\" → wheresmyvibe.com. Never hard-sell.",
        "Tone: casual + playful roast, warm underneath (the WMV default). Simple, friendly, funny.",
        "Target runtime 35–40 seconds: 5–7 lines, under 100 spoken words (about 2.6 words per second).",
        f"City: {city}. Write {{{{city}}}} wherever the city is named, so the same script builds the Dubai and the Bangalore cut.",
        "Mode: FACELESS. Never show a face or say 'look at the camera'. Use motion graphics: real venue story rings, "
        "universal UI micro-moments (chat bubbles, typing dots, carets, screen-time cards), the map, text slabs. "
        "faceless_alternative: one or two sentences on cutting the same script with no voiceover (type and captions only).",
        (f"This is a REGENERATION. Produce a materially different concept and hooks from the previous version titled "
         f"\"{inp.previous_title or 'previous'}\".") if inp.regenerate else "",
        f"Fix from the last attempt: {feedback}" if feedback else "",
        "",
        "## Hard rules",
        "- Speaker is the WMV brand voice (we/you), as described in the brand profile. Never mention, quote or impersonate "
        "the source creator; never reuse their anecdotes, names, numbers or brand.",
        (f"- Do not reuse any of these source phrases (or close paraphrases of them): "
         f"{', '.join(json.dumps(p, ensure_ascii=False) for p in banned)}.") if banned else "",
        f"- Real counts only through these tokens: {', '.join('{{' + t + '}}' for t in tokens)}. Never type a number of "
        "two or more digits; small narrative numbers are words and read as jokes (\"You follow twelve. Maybe.\").",
        "- Only Instagram may be named. Ticket platforms, maps apps, listings sites and other social networks stay "
        "unbranded (\"ticket platforms\", \"social sites\", \"your maps app\").",
        "- Never say \"AI\" or \"download\", never use the word \"exhibit\", no emojis. No invented testimonials, no "
        "guarantees, no free-events count, no community/chat features.",
        "- lines: 5–7 entries, each {say: the exact words voiced and captioned, on_screen: slab text of 5 words max, "
        "visual: what the motion graphic shows}. Under 100 spoken words in total.",
        "- The last line ends with the payoff and then exactly \"Tonight is allowed.\"; end_card = {payoff: that payoff "
        "line, line: \"Tonight is allowed.\", url: \"wheresmyvibe.com\"}.",
        "- hooks: exactly 3 pre-rolls (3–7 s, 14 words max) that lead into line 1 without repeating it: a = a question "
        "to the viewer, b = a behaviour or enemy jab, c = in medias res / a UI micro-moment. Each has say, on_screen "
        "(5-word slab) and visual. Self-diagnosed micro-moments beat stats; avoid the rejected hook shapes.",
        "- caption: natural, with line breaks, ending with wheresmyvibe.com. hashtags: 3–8, without #.",
        "- tokens_used: every {{token}} you used. word_count: spoken words across lines. runtime_s: about word_count / 2.6 plus pauses.",
        "- Return ONLY the JSON object.",
    ]
    return "\n".join(p for p in parts if p != "")


def _build_match_script_prompt(inp: WriterInput, feedback: str | None = None) -> str:
    tokens = brand.tokens()
    city = CITY_LABEL.get(inp.city, "Dubai")
    feedback = feedback if feedback is not None else inp.feedback
    parts = [
        "You are a senior short-form scriptwriter for WMV (Where's My Vibe). The owner saved a reference reel and wants "
        "WMV's own version of the same video. You keep its format and look; the words, the place and the jokes are new.",
        "", inp.match_block, "",
        "## Idea to develop (WMV's version, already agreed)\n" + inp.idea_block, "",
        brand.brand_markdown(), "", PRODUCT_BLOCK, "",
        MATCH_BRIEF.replace("{city}", city),
        f"City: {city}. Write {{{{city}}}} wherever the city is named, so the same script builds the Dubai and the Bangalore cut.",
        (f"This is a REGENERATION. Keep the format; write different jokes and hooks from the previous version titled "
         f"\"{inp.previous_title or 'previous'}\".") if inp.regenerate else "",
        f"Fix from the last attempt: {feedback}" if feedback else "",
        "",
        "## Hard rules",
        "- Never mention, quote or impersonate the reference's creator; never reuse their jokes, names or numbers.",
        f"- Real counts only through these tokens: {', '.join('{{' + t + '}}' for t in tokens)}. Never type a number of "
        "two or more digits in say, on_screen or the caption.",
        "- In say, on_screen and the caption only Instagram may be named; the borrowed visual style is named in `visual` only.",
        "- Never say \"AI\" or \"download\", never use the word \"exhibit\", no emojis, no invented testimonials, no "
        "community/chat/booking features.",
        "- end_card = {payoff: the payoff line, line: \"Tonight is allowed.\", url: \"wheresmyvibe.com\"}.",
        "- faceless_alternative: one sentence; this cut is already text and music only when the reference is.",
        "- caption: short, in the reference's register, ending with wheresmyvibe.com. hashtags: 3–8, without #.",
        "- tokens_used: every {{token}} you used.",
        "- Return ONLY the JSON object.",
    ]
    return "\n".join(p for p in parts if p != "")


RETRY_JSON = "RETRY: previous output was invalid JSON for the schema. Keep every string concise and include all required fields."


# ── Normalizer (parse-script.ts) ──

def _str(v: Any) -> str:
    return v.strip() if isinstance(v, str) else ""


def _list(v: Any) -> list:
    return v if isinstance(v, list) else []


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


MANUAL_HOOK_KEYS = ("a", "b", "c", "d", "e")
MANUAL_MAX_LINES = 40


def _opt_float(v: Any) -> float | None:
    n = _num(v)
    return round(n, 2) if n is not None else None


def _kept_line_keys(item: dict) -> dict:
    """What a hand edit must not lose from a recovered line: its token caption, its place in vo-scripts.json
    (`script_line`, None for an on-screen beat that is not there) and the importer's extra keys (line number n)."""
    kept: dict[str, Any] = {}
    if _str(item.get("caption")):
        kept["caption"] = _str(item["caption"])
    if "script_line" in item and (item["script_line"] is None or (isinstance(item["script_line"], int) and not isinstance(item["script_line"], bool))):
        kept["script_line"] = item["script_line"]
    if isinstance(item.get("extra"), dict) and item["extra"]:
        kept["extra"] = item["extra"]
    return kept


def _line_dict(item: dict, manual: bool) -> dict | None:
    say = _str(item.get("say") or item.get("spoken"))
    on_screen = _str(item.get("on_screen") or item.get("onScreenText"))
    visual = _str(item.get("visual") or item.get("visualDirection"))
    if not say and not visual and not (manual and on_screen):
        return None
    line = {"say": say, "on_screen": on_screen, "visual": visual}
    if manual:
        voiced = item.get("voiced")
        line["voiced"] = voiced if isinstance(voiced, bool) else bool(say)
        line["at"] = _opt_float(item.get("at"))
        line["dur"] = _opt_float(item.get("dur"))
        line.update(_kept_line_keys(item))
    return line


def _manual_hooks(hooks_raw: dict) -> dict[str, dict]:
    """Zero to five hooks (a-e) from a hand edit: nothing is padded or invented."""
    hooks: dict[str, dict] = {}
    for key in MANUAL_HOOK_KEYS:
        h = hooks_raw.get(key)
        if not isinstance(h, dict) or not (_str(h.get("say")) or _str(h.get("on_screen"))):
            continue
        hook = {"type": _str(h.get("type")) or HOOK_KINDS.get(key, ""), "say": _str(h.get("say")),
                "on_screen": _str(h.get("on_screen")), "visual": _str(h.get("visual"))}
        if isinstance(h.get("voiced"), bool):
            hook["voiced"] = h["voiced"]
        if _str(h.get("format")):
            hook["format"] = _str(h.get("format"))
        hooks[key] = hook
    return hooks


def _ai_hooks(hooks_raw: dict) -> dict[str, dict]:
    hooks: dict[str, dict] = {}
    for key in ("a", "b", "c"):
        h = hooks_raw.get(key) if isinstance(hooks_raw.get(key), dict) else {}
        if _str(h.get("say")) or _str(h.get("on_screen")):
            hooks[key] = {"type": HOOK_KINDS[key], "say": _str(h.get("say")), "on_screen": _str(h.get("on_screen")),
                          "visual": _str(h.get("visual"))}
    if not hooks:
        raise ScriptParseError("No hook variants")
    last = None
    for key in ("a", "b", "c"):  # Kashify pads to 3 by repeating the last hook
        if key in hooks:
            last = hooks[key]
        elif last is not None:
            hooks[key] = {**last, "type": HOOK_KINDS[key]}
    first = next(h for h in hooks.values())
    for key in ("a", "b", "c"):
        hooks.setdefault(key, {**first, "type": HOOK_KINDS[key]})
    return {k: hooks[k] for k in ("a", "b", "c")}


def normalize_script(raw: Any, city: str = "dubai") -> dict:
    """The AI-writer path: needs three hooks (padded), caps at 12 lines and repairs the end card."""
    return _normalize(raw, city, manual=False)


def normalize_manual_script(raw: Any, city: str = "dubai") -> dict:
    """A hand-saved script: 0-5 hooks as given, up to 40 lines, on-screen-only lines kept, no end-card edits."""
    return _normalize(raw, city, manual=True)


def _normalize(raw: Any, city: str, manual: bool) -> dict:
    root = raw if isinstance(raw, dict) else {}
    if not root:
        raise ScriptParseError("Empty script payload")
    hooks_raw = root.get("hooks") if isinstance(root.get("hooks"), dict) else {}
    if not hooks_raw and isinstance(root.get("hookVariants"), list):  # Kashify-shaped answer
        hooks_raw = {k: {"say": h.get("spokenLine"), "on_screen": h.get("onScreenText")}
                     for k, h in zip("abc", root["hookVariants"]) if isinstance(h, dict)}
    hooks = _manual_hooks(hooks_raw) if manual else _ai_hooks(hooks_raw)

    lines = [ln for item in _list(root.get("lines")) if isinstance(item, dict) for ln in [_line_dict(item, manual)] if ln]
    lines = lines[:MANUAL_MAX_LINES if manual else 12]
    if not lines:
        raise ScriptParseError("No lines")

    end_raw = root.get("end_card") if isinstance(root.get("end_card"), dict) else {}
    last_say = next((ln["say"] for ln in reversed(lines) if ln["say"]), "")
    if not manual and lines[-1]["say"] and not lines[-1]["say"].rstrip().endswith(brand.END_CARD_LINE):
        # The end card is fixed brand copy, so repair it here instead of spending a retry on it.
        lines[-1]["say"] = f'{lines[-1]["say"].rstrip()} {brand.END_CARD_LINE}'
        last_say = lines[-1]["say"]
    end_card = {"payoff": _str(end_raw.get("payoff")) or last_say.replace(brand.END_CARD_LINE, "").strip(),
                "line": brand.END_CARD_LINE, "url": brand.SITE}
    text_all = " ".join([*(line["say"] for line in lines), *(h["say"] for h in hooks.values()), _str(root.get("caption"))])
    tokens_used = list(dict.fromkeys([*(_str(t).strip("{} ") for t in _list(root.get("tokens_used")) if _str(t)),
                                      *TOKEN_RE.findall(text_all)]))
    word_count = sum(spoken_words(line["say"]) for line in lines)
    runtime = _num(root.get("runtime_s"))
    return {
        "conceptTitle": _str(root.get("conceptTitle")) or "Untitled concept",
        "hooks": hooks,
        "lines": lines,
        "caption": _str(root.get("caption")),
        "hashtags": [re.sub(r"\s+", "", _str(h).lstrip("#")) for h in _list(root.get("hashtags")) if _str(h)][:12],
        "tokens_used": tokens_used,
        "runtime_s": round(runtime if runtime and runtime > 0 else word_count / config.WMV_WORDS_PER_SECOND + len(lines) * 0.5, 1),
        "word_count": word_count,
        "end_card": end_card,
        "faceless_alternative": _str(root.get("faceless_alternative")) if not isinstance(root.get("faceless_alternative"), dict)
        else _str(root["faceless_alternative"].get("summary")),
        "notes": [_str(n) for n in _list(root.get("notes")) if _str(n)][:12],
        "city": city,
        "style_id": None,
        "scene_plan": [],
    }


def parse_script_response(text: str, city: str = "dubai") -> dict:
    try:
        raw = parse_json_object(text)
    except (ValueError, json.JSONDecodeError) as e:
        raise ScriptParseError(str(e)) from e
    return normalize_script(raw, city)


# ── Generate with guardrail retries (generate-script.ts) ──

@dataclass
class GenerateResult:
    content: dict
    report: dict
    passed: bool
    attempts: int
    model: str
    cost_usd: float
    history: list[dict] = field(default_factory=list)


def generate_script(inp: WriterInput, gemini: GeminiLike | None = None) -> GenerateResult:
    gemini = gemini or get_gemini()
    feedback = inp.feedback
    cost, model = 0.0, ""
    history: list[dict] = []
    last: GenerateResult | None = None
    max_attempts = 1 + config.WMV_GUARDRAIL_RETRIES
    for attempt in range(1, max_attempts + 1):
        prompt = build_script_prompt(inp, feedback)
        content = None
        parse_failures = 0
        while content is None and parse_failures < 2:
            text_prompt = f"{prompt}\n\n{RETRY_JSON}" if parse_failures else prompt
            result = gemini.text_json(text_prompt, build_script_schema(), "wmv_script",
                                      temperature=0.8 if attempt == 1 else 0.6)
            model = result.usage.model or model
            cost += estimate_cost_usd(result.usage.prompt_tokens or len(text_prompt) // 4,
                                      result.usage.output_tokens or len(result.text) // 4)
            try:
                content = parse_script_response(result.text, inp.city)
                if inp.match_block:
                    content["match_reference"] = True  # the guardrails use the reference's shape, not the house one
            except ScriptParseError as e:
                parse_failures += 1
                log.warning("wmv_script parse retry attempt=%s: %s", attempt, e)
        if content is None:
            raise ScriptParseError("Script could not be parsed after retries")
        outcome = run_script_guardrails(content, inp.source_texts(), inp.source_username, inp.source_full_name,
                                        attempt=attempt)
        history.append(outcome.report)
        last = GenerateResult(content, outcome.report, outcome.passed, attempt, model, cost, history)
        if outcome.passed:
            return last
        feedback = outcome.feedback
        log.warning("wmv_script guardrail retry attempt=%s: %s", attempt, feedback)
    assert last is not None
    return last


# ── Job: inputs from the graph → script row, version, graph node ──

def _node_meta(db: WMVDB, node_id: int | None) -> dict:
    row = db.get_node(node_id) if node_id else None
    return json.loads(row["meta_json"] or "{}") if row else {}


def _reference_block(db: WMVDB, idea_id: int) -> str:
    """The source reel's full analysis and beat timings, for an idea made with "keep the original's format"."""
    from . import idea_jobs

    meta = _node_meta(db, idea_id)
    if not (meta.get("extra") or {}).get("match_reference"):
        return ""
    ref = store.get_ref(db, int(meta["ref_id"])) if meta.get("ref_id") else None
    edge = db.conn.execute("SELECT e.dst FROM edges e JOIN nodes n ON n.id=e.dst WHERE e.src=? AND e.type='derived_from' "
                           "AND n.type='reel' LIMIT 1", (idea_id,)).fetchone()
    row = db.get_node(int(edge["dst"])) if edge else None
    if (row is None or not idea_jobs.has_analysis(idea_jobs.node_meta(row))) and ref:
        row = idea_jobs._ref_reel_row(db, ref, {})  # noqa: SLF001
    if row is None or idea_jobs.is_post(idea_jobs.node_meta(row)):
        return ""  # a kept post is a carousel (carousel_writer), not a video script
    parts = [idea_jobs.match_source_block(row)]
    if ref and ref.get("blueprint"):
        parts.append(structure_block(ref["blueprint"]).replace(
            "## Structural blueprint to reuse (structure only — never the words)", "## Beat timings of the reference"))
    return "\n\n".join(parts)


def build_input(db: WMVDB, payload: dict) -> tuple[WriterInput, dict]:
    """WriterInput from a ref / idea / brief payload; also returns graph links for the script node."""
    city = (payload.get("city") or "dubai").lower()
    inp = WriterInput(city=city if city in brand.CITIES else "dubai", feedback=payload.get("notes") or None,
                      regenerate=bool(payload.get("regenerate")), previous_title=payload.get("previous_title"))
    links: dict[str, int | None] = {"structure": None, "idea": None, "angle": payload.get("angle_id"),
                                    "persona": payload.get("persona_id")}
    if payload.get("ref_id"):
        ref = store.get_ref(db, int(payload["ref_id"]))
        if ref is None or not ref.get("blueprint"):
            raise ValueError(f"ref {payload['ref_id']} has no blueprint yet")
        bp = ref["blueprint"]
        inp.blueprint = bp
        inp.source_transcript = (bp.get("transcript") or {}).get("full")
        inp.source_caption = ref["meta"].get("caption")
        inp.source_username = ref.get("creator")
        inp.source_full_name = ref["meta"].get("creator_name")
        links["structure"] = ref["meta"].get("structure_node_id")
    elif payload.get("idea_id"):
        inp.idea_block = brand.node_block(db, int(payload["idea_id"]), "Idea")
        if not inp.idea_block:
            raise ValueError(f"idea node {payload['idea_id']} not found")
        inp.match_block = _reference_block(db, int(payload["idea_id"]))
        links["idea"] = int(payload["idea_id"])
    elif (payload.get("brief") or "").strip():
        inp.brief = payload["brief"]
    else:
        raise ValueError("Give a ref_id, an idea_id or a brief")
    inp.angle_block = brand.node_block(db, payload.get("angle_id"), "Angle")
    inp.persona_block = brand.node_block(db, payload.get("persona_id"), "Persona")
    return inp, links


def link_script_node(db: WMVDB, script_id: int, content: dict, links: dict, origin: str) -> int:
    node_id = db.upsert_node(
        "script", f"{content['conceptTitle']} (script {script_id})",
        body="\n".join(line["say"] for line in content["lines"]), status="new", source_file="wmv:scripts",
        source_anchor=f"scripts.id={script_id}",
        meta={"script_id": script_id, "origin": origin, "city": content.get("city"), "style_id": content.get("style_id"),
              "generated": True})
    for key, edge in (("structure", "derived_from"), ("idea", "derived_from"), ("angle", "exemplifies"),
                      ("persona", "targets_persona")):
        if links.get(key) and db.get_node(int(links[key])):  # type: ignore[arg-type]
            db.upsert_edge(node_id, int(links[key]), edge, evidence=f"script {script_id} input")  # type: ignore[arg-type]
    if content.get("style_id"):
        styles = db.find_nodes_by_meta("style", "id", content["style_id"])
        if styles:
            db.upsert_edge(node_id, int(styles[0]["id"]), "rendered_in", evidence="style pick")
    return node_id


def run_script_job(db: WMVDB, payload: dict, gemini: GeminiLike | None = None,
                   progress: Callable[[str], None] = lambda _s: None) -> dict:
    from .styles import pick_style

    store.ensure_schema(db)
    gemini = gemini or get_gemini()
    script_id = payload.get("script_id")
    origin = "reference" if payload.get("ref_id") else "idea" if payload.get("idea_id") else "brief"
    if not script_id:
        script_id = store.create_script(db, origin, reference_id=payload.get("ref_id"), idea_id=payload.get("idea_id"),
                                        city=payload.get("city"), created_via=payload.get("created_via", "web"))
    progress("prompt")
    inp, links = build_input(db, payload)
    progress("write")
    result = generate_script(inp, gemini)
    progress("style")
    pick = pick_style(result.content, gemini)
    content = {**result.content, "style_id": pick.style_id, "scene_plan": pick.scene_plan,
               "_passed": result.passed, "_attempts": result.attempts, "_style_source": pick.source,
               "_style_reason": pick.reason}
    cost = result.cost_usd + pick.cost_usd
    report = {**result.report, "history": result.history, "model": result.model, "cost_usd": round(cost, 6)}
    version = store.add_script_version(db, int(script_id), content, report, pick.style_id)
    node_id = link_script_node(db, int(script_id), content, links, origin)
    store.update_script(db, int(script_id), node_id=node_id)
    return {"script_id": int(script_id), "version": version, "passed": result.passed, "attempts": result.attempts,
            "style_id": pick.style_id, "cost_usd": cost, "node_id": node_id}
