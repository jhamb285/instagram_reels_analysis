"""Pick one animation style (styles.yaml, 17 styles / 61 videos) for a script and plan a scene per line.

A text-only Gemini call reads the script plus the catalogue and returns
{style_id, reason, scene_plan[{line_idx, style_component, reuse_example}]}. Anything invalid, or
any failure, falls back to deterministic mood-tag matching, so a pick always exists.
"""
from __future__ import annotations

import functools
import re
from collections import Counter
from dataclasses import dataclass, field

import yaml

from . import config
from .gemini import GeminiLike, estimate_cost_usd, parse_json_object

# HyperFrames shared modules (wmv-hyperframes/CLAUDE.md) per beat of the motion beat map.
BEAT_COMPONENTS = {
    "hook": "QuestionHook slab (frame 0, pale ink on black)",
    "spiral": "evidence beat (story rings / UI pile-up)",
    "turn": "drop on the beat: TruthCard",
    "product": "ProductBlock: one map, sorted by vibe",
    "resolve": "EndCard: payoff → Tonight is allowed. → wheresmyvibe.com",
}

MOOD_KEYWORDS: dict[str, tuple[str, ...]] = {
    "playful": ("guess", "maybe", "honest", "brunch", "funny", "joke", "?", "you pick", "again"),
    "warm": ("friend", "tonight is allowed", "together", "your people", "relief"),
    "explainer": ("here's", "how", "every day", "follows", "scans", "reads", "puts", "sorted"),
    "investigative": ("number", "guess", "how many", "where", "evidence", "clue", "pieces", "why"),
    "roast": ("still", "again", "seriously", "your thumb", "scroll", "excuse", "same three"),
    "deadpan": ("error", "nothing", "zero", "no plan", "idk"),
    "geographic": ("map", "city", "{{city}}", "near", "around"),
    "concerned": ("missed", "never see", "alone", "lost", "gone", "expired"),
    "loud": ("!", "every single", "all of them", "everything"),
    "casual": ("chat", "group", "text", "typing", "lol"),
    "calm": ("just pick", "exhale", "relax"),
}
HOUSE_PRIOR = {"voxA": 1.5, "maxtype": 0.5}  # every WMV script is a Vox explainer; V4 type is the house look


@dataclass
class Style:
    id: str
    name: str
    sub: str
    description: str
    mood_tags: list[str]
    beat_affinities: list[str]
    recipe: str
    examples: list[dict]

    def example_files(self, kind: str | None = None) -> list[str]:
        return [e["file"] for e in self.examples if kind is None or e.get("kind") == kind]


@dataclass
class StylePick:
    style_id: str
    scene_plan: list[dict]
    source: str
    reason: str = ""
    cost_usd: float = 0.0
    errors: list[str] = field(default_factory=list)


@functools.lru_cache(maxsize=4)
def _load(path: str) -> tuple[Style, ...]:
    data = yaml.safe_load(open(path, encoding="utf-8")) or {}
    return tuple(Style(id=s["id"], name=s["name"], sub=s.get("sub", ""), description=s.get("description", ""),
                       mood_tags=list(s.get("mood_tags", [])), beat_affinities=list(s.get("beat_affinities", [])),
                       recipe=s.get("recipe", ""), examples=list(s.get("examples", [])))
                 for s in data.get("styles", []))


def catalogue() -> list[Style]:
    return list(_load(str(config.STYLES_YAML)))


def catalogue_json() -> list[dict]:
    return [{"id": s.id, "name": s.name, "sub": s.sub, "description": s.description, "mood_tags": s.mood_tags,
             "beat_affinities": s.beat_affinities, "recipe": s.recipe, "examples": s.examples} for s in catalogue()]


def beat_for_line(index: int, total: int, line: dict) -> str:
    text = f"{line.get('say', '')} {line.get('on_screen', '')}".lower()
    if index == 0:
        return "hook"
    if index == total - 1:
        return "resolve"
    if re.search(r"where's my vibe|wheresmyvibe|\bwmv\b|\bmap\b|we've got|we follow|we read", text):
        return "product"
    if index == max(1, round(total * 0.4)):
        return "turn"
    return "spiral"


def infer_moods(content: dict) -> Counter:
    text = " ".join([content.get("conceptTitle", ""), *(line.get("say", "") for line in content.get("lines", [])),
                     *(h.get("say", "") for h in (content.get("hooks") or {}).values())]).lower()
    moods: Counter = Counter()
    for mood, words in MOOD_KEYWORDS.items():
        moods[mood] = sum(text.count(w) for w in words)
    return moods


def scene_plan_for(style: Style, content: dict) -> list[dict]:
    lines = content.get("lines", [])
    full = style.example_files("full") or style.example_files()
    hooks = style.example_files("hook")
    plan = []
    for i, line in enumerate(lines):
        beat = beat_for_line(i, len(lines), line)
        pool = hooks if (beat == "hook" and hooks) else full
        plan.append({"line_idx": i, "beat": beat, "style_component": f"{style.name} · {BEAT_COMPONENTS[beat]}",
                     "reuse_example": pool[i % len(pool)] if pool else ""})
    return plan


def fallback_pick(content: dict, reason: str = "mood-tag match") -> StylePick:
    styles = catalogue()
    moods = infer_moods(content)
    beats = {beat_for_line(i, len(content.get("lines", [])), line) for i, line in enumerate(content.get("lines", []))}
    best, best_score = styles[0], float("-inf")
    for style in styles:
        score = sum(moods.get(tag, 0) for tag in style.mood_tags) + 0.5 * len(beats & set(style.beat_affinities)) \
            + HOUSE_PRIOR.get(style.id, 0.0)
        if score > best_score:
            best, best_score = style, score
    top = ", ".join(f"{m}:{n}" for m, n in moods.most_common(3) if n)
    return StylePick(best.id, scene_plan_for(best, content), "fallback",
                     f"{reason}; moods {top or 'none'} → {best.name}")


STYLE_SCHEMA = {"type": "OBJECT", "properties": {
    "style_id": {"type": "STRING"}, "reason": {"type": "STRING"},
    "scene_plan": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "line_idx": {"type": "INTEGER"}, "style_component": {"type": "STRING"}, "reuse_example": {"type": "STRING"}},
        "required": ["line_idx", "style_component", "reuse_example"]}}},
    "required": ["style_id", "reason", "scene_plan"]}


def build_style_prompt(content: dict) -> str:
    rows = []
    for s in catalogue():
        files = ", ".join(f"{e['file']} ({e.get('kind', 'full')})" for e in s.examples[:8])
        rows.append(f"- {s.id} · {s.name} ({s.sub}) · moods: {', '.join(s.mood_tags)} · beats: "
                    f"{', '.join(s.beat_affinities)}\n  {s.description}\n  examples: {files}")
    lines = "\n".join(f"{i}. {line.get('say', '')}  [on screen: {line.get('on_screen', '')}] [visual: {line.get('visual', '')}]"
                      for i, line in enumerate(content.get("lines", [])))
    return "\n".join([
        "You are the motion director for WMV's faceless vertical videos (HyperFrames: HTML + GSAP → MP4).",
        "Pick ONE style from the catalogue for this script (one style per script) and plan one scene per line,",
        "reusing an existing example video from that style wherever a comp can be reused.",
        "", "## Script", f"Title: {content.get('conceptTitle', '')}", lines,
        "", "## Beat map", "hook 0–3 s · spiral 3–11 s · turn 11–13 s (drop) · product 13–25 s · resolve 25–30 s",
        "", "## Style catalogue", *rows,
        "", "Rules: style_id must be one of the ids above. scene_plan has one entry per line (line_idx from 0). "
        "reuse_example must be a file listed under the chosen style, or an empty string. Return ONLY the JSON object.",
    ])


def pick_style(content: dict, gemini: GeminiLike | None) -> StylePick:
    if gemini is None:
        return fallback_pick(content, "no model")
    prompt = build_style_prompt(content)
    cost = 0.0
    try:
        result = gemini.text_json(prompt, STYLE_SCHEMA, "wmv_style", temperature=0.3, max_output_tokens=2048)
        cost = estimate_cost_usd(result.usage.prompt_tokens or len(prompt) // 4,
                                 result.usage.output_tokens or len(result.text) // 4)
        data = parse_json_object(result.text)
        styles = {s.id: s for s in catalogue()}
        style = styles.get(str(data.get("style_id", "")).strip())
        if style is None:
            raise ValueError(f"unknown style_id {data.get('style_id')!r}")
        n = len(content.get("lines", []))
        default_plan = scene_plan_for(style, content)
        allowed = set(style.example_files())
        plan_by_idx: dict[int, dict] = {}
        for entry in data.get("scene_plan") or []:
            if not isinstance(entry, dict):
                continue
            idx = entry.get("line_idx")
            if not isinstance(idx, int) or not 0 <= idx < n or idx in plan_by_idx:
                continue
            example = str(entry.get("reuse_example") or "")
            plan_by_idx[idx] = {
                "line_idx": idx, "beat": default_plan[idx]["beat"],
                "style_component": str(entry.get("style_component") or default_plan[idx]["style_component"]),
                "reuse_example": example if example in allowed or example == "" else default_plan[idx]["reuse_example"],
            }
        plan = [plan_by_idx.get(i, default_plan[i]) for i in range(n)]
        return StylePick(style.id, plan, "gemini", str(data.get("reason", "")), cost)
    except Exception as e:  # noqa: BLE001 — any model/parse failure → deterministic pick
        pick = fallback_pick(content, f"fallback after model error: {type(e).__name__}")
        pick.cost_usd = cost
        pick.errors.append(str(e)[:300])
        return pick
