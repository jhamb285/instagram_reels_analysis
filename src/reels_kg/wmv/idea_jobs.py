"""LLM jobs that grow the idea list: `idea_from_ref` (an idea from a reel's blueprint) and `hooks_more`
(new hook lines for an idea), plus `start_from_reel`, which queues them.

Both go through gemini.get_gemini(), so they run on the Mac relay like script writing does.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable

from . import brand, carousel_spec, hook_scores, ideas_prompt, ideas_store, jobs, look, store, writer
from .db import WMVDB
from .gemini import GeminiLike, estimate_cost_usd, get_gemini, parse_json_object
from .guardrails import banned_phrases_from_source

log = logging.getLogger("wmv.idea_jobs")

CONTENT_TYPES = ideas_store.CONTENT_TYPES
MIN_HOOKS, MAX_HOOKS = 3, 5
MAX_NEW_HOOKS = 10
ANGLE_CODES = ", ".join(carousel_spec.ANGLES)
CHOICE_LIMIT = 40


class IdeaGenError(ValueError):
    """The model's answer could not be used."""

    code = "idea_parse"


class SourceError(ValueError):
    """The reel to make an idea from cannot be resolved."""


# ── queueing ──

def _ref_for_reel_node(db: WMVDB, reel_node_id: int) -> tuple[int | None, str | None]:
    """(ref id, url) for a reel node: the reference whose blueprint made it, else its saved link."""
    row = db.get_node(reel_node_id)
    if row is None or row["type"] != "reel":
        raise SourceError(f"Reel node {reel_node_id} not found")
    found = db.conn.execute("SELECT id FROM refs WHERE json_valid(meta_json) AND "
                            "json_extract(meta_json, '$.reel_node_id')=? ORDER BY id DESC LIMIT 1",
                            (reel_node_id,)).fetchone()
    url = json.loads(row["meta_json"] or "{}").get("url")
    return (int(found["id"]) if found else None), url


NOT_ANALYSED = ("This post hasn't been analysed yet. Send the link to Kronus on Telegram first; it appears in "
                "Reels within a minute, then try again.")


class NotAnalysed(SourceError):
    """A post link whose analysis is not in Reels yet (the API answers 409)."""


def node_meta(row: Any) -> dict:
    return json.loads(row["meta_json"] or "{}") if row is not None else {}


def has_analysis(meta: dict) -> bool:
    """True when the node carries stored analysis the idea writer can work from (a summary, sections or a hook note)."""
    return bool(meta.get("from_brain") and (meta.get("summary") or meta.get("analysis") or meta.get("hook_description")
                                            or meta.get("hook_text")))


def is_post(meta: dict) -> bool:
    """A post or carousel (not a video reel): the blueprint path, which downloads a video, cannot take it."""
    return (meta.get("post_type") or "reel") != "reel" or "instagram.com/p/" in str(meta.get("url") or "")


def find_analysed_node(db: WMVDB, url: str) -> Any | None:
    """The imported reel node for a link (by shortcode, then by URL) that has stored analysis, else None."""
    from . import reels

    code, canonical = reels.shortcode_of(url), reels.normalize(url)
    for key, value in (("shortcode", code), ("url", canonical), ("url", url.strip())):
        for row in (db.find_nodes_by_meta("reel", key, value) if value else []):
            if has_analysis(node_meta(row)):
                return row
    return None


def _enqueue_from_node(db: WMVDB, node_id: int, idea_job: dict) -> dict:
    job_id = jobs.enqueue_idea_from_node(db, {"reel_node_id": node_id, **idea_job})
    return {"ref_id": None, "job_id": job_id, "job_kind": "idea_from_node", "cached": True}


def _start_from_node_id(db: WMVDB, node_id: int, idea_job: dict) -> dict | None:
    """The idea_from_node job when this node should skip the blueprint (a post, or a reel the copier cannot take)."""
    from . import reels

    row = db.get_node(node_id)
    if row is None or row["type"] != "reel":
        raise SourceError(f"Reel node {node_id} not found")
    meta = node_meta(row)
    if not has_analysis(meta):
        return None
    if is_post(meta) or not reels.copy_support(meta.get("url"), meta.get("post_type"))[0]:
        return _enqueue_from_node(db, node_id, idea_job)
    return None


def _start_from_url(db: WMVDB, url: str, idea_job: dict) -> tuple[dict | None, int | None]:
    """(job to return now, node id to fall back on). A /p/ link must have an analysed node, else NotAnalysed."""
    node = find_analysed_node(db, url)
    if re.search(r"instagram\.com/p/", url):
        if node is None:
            raise NotAnalysed(NOT_ANALYSED)
        return _enqueue_from_node(db, int(node["id"]), idea_job), None
    return None, int(node["id"]) if node is not None else None


def start_from_reel(db: WMVDB, *, url: str | None = None, reel_node_id: int | None = None, ref_id: int | None = None,
                    content_type: str = "either", city: str | None = None, created_via: str = "web",
                    match: bool | None = None) -> dict:
    """Queue what an idea from a reel needs. Returns {ref_id, job_id, job_kind, cached}: poll `job_id`. For a video
    reel `job_kind` is `blueprint` (its result carries `next_job_id`, the idea_from_ref job, whose result carries
    `idea_id`) or `idea_from_ref`; for a post, or a reel already analysed in Reels, it is `idea_from_node`, whose
    result carries `idea_id` directly. A /p/ link nobody analysed yet raises NotAnalysed."""
    store.ensure_schema(db)
    if sum(v is not None for v in (url, reel_node_id, ref_id)) != 1:
        raise SourceError("Give exactly one of url, reel_node_id or ref_id")
    if content_type not in CONTENT_TYPES:
        raise SourceError(f"content_type must be one of {list(CONTENT_TYPES)}")
    # city None = the source's own city when it names one of ours (else Dubai); match None = keep a post's format
    idea_job = {"content_type": content_type, "city": city, "created_via": created_via, "match": match}
    city = city or "dubai"
    fallback: int | None = None
    if reel_node_id is not None:
        direct = _start_from_node_id(db, reel_node_id, idea_job)
        if direct is not None:
            return direct
        fallback = reel_node_id if has_analysis(node_meta(db.get_node(reel_node_id))) else None
        ref_id, url = _ref_for_reel_node(db, reel_node_id)
        if ref_id is None and not url:
            raise SourceError(f"Reel node {reel_node_id} has no link to analyse")
    elif url is not None:
        direct, fallback = _start_from_url(db, url, idea_job)
        if direct is not None:
            return direct
    if ref_id is not None:
        ref = store.get_ref(db, ref_id)
        if ref is None:
            raise SourceError(f"Reference {ref_id} not found")
        if ref["status"] != "blueprinted":
            url = ref["url"]
        else:
            job_id = jobs.enqueue(db, "idea_from_ref", {"ref_id": ref_id, **idea_job}, ref_id=ref_id)
            return {"ref_id": ref_id, "job_id": job_id, "job_kind": "idea_from_ref", "cached": True}
    then = {**idea_job, "fallback_node_id": fallback} if fallback is not None else idea_job
    queued = jobs.enqueue_reel(db, str(url), auto_script=False, city=city, created_via=created_via, then_idea=then)
    if queued["job_id"] is None:  # blueprinted already: no blueprint job to wait for
        job_id = jobs.enqueue(db, "idea_from_ref", {"ref_id": queued["ref_id"], **idea_job}, ref_id=queued["ref_id"])
        return {"ref_id": queued["ref_id"], "job_id": job_id, "job_kind": "idea_from_ref", "cached": True}
    return {"ref_id": queued["ref_id"], "job_id": queued["job_id"], "job_kind": "blueprint", "cached": False}


# ── shared prompt pieces ──

def _names(db: WMVDB, node_type: str) -> str:
    rows = db.conn.execute("SELECT title FROM nodes WHERE type=? AND status NOT IN ('killed','rejected') "
                           "ORDER BY title LIMIT ?", (node_type, CHOICE_LIMIT)).fetchall()
    return ", ".join(r["title"] for r in rows)


def _s(description: str | None = None) -> dict:
    return {"type": "STRING", **({"description": description} if description else {})}


def _hook_item() -> dict:
    return {"type": "OBJECT", "properties": {"type": _s("Hook type, e.g. question, behaviour, in medias res"),
                                              "line": _s("The hook line"), "sub": _s("Optional sub line")},
            "required": ["line"]}


def _hook_rules(content_type: str) -> str:
    if content_type == "carousel":
        return ("Carousel cover hooks: 8 words or fewer, a question, a guess-reveal or a phone moment the viewer "
                "recognises as their own. The number is the punchline, never the opener. No WMV on the cover.")
    return ("Video hooks: spoken pre-roll lines, 14 words or fewer, a question to the viewer, a behaviour jab or an "
            "in-medias-res phone moment. Self-diagnosed micro-moments beat statistics.")


def _brand_rules_block() -> str:
    rules, keepers = ideas_prompt.load_brand_rules()
    return f"## WMV brand rules\n{rules}\n\n## Hooks the client picked (the pattern to match)\n{keepers}"


def _clean_hooks(raw: Any, banned: list[str]) -> tuple[list[dict], list[str]]:
    """(usable hooks, dropped lines). A hook is dropped when it breaks a brand rule or repeats a source phrase."""
    kept, dropped = [], []
    for item in raw if isinstance(raw, list) else []:
        data = {"line": item} if isinstance(item, str) else item if isinstance(item, dict) else {}
        line = str(data.get("line") or "").strip()
        if not line:
            continue
        lowered = line.lower()
        if ideas_prompt.brand_flags(line) or any(p.lower() in lowered for p in banned):
            dropped.append(line)
            continue
        kept.append({"type": str(data.get("type") or "").strip(), "line": line, "sub": str(data.get("sub") or "").strip()})
    return kept, dropped


def _ask(gemini: GeminiLike, prompt: str, schema: dict, label: str, pictures: list | None = None) -> tuple[dict, float, str]:
    """`pictures`: the reference's slides or frames (look.media_parts), shown to the model with the prompt."""
    answer = look.ask(gemini, prompt, schema, label, pictures or [], temperature=0.8)
    cost = estimate_cost_usd(answer.usage.prompt_tokens or len(prompt) // 4, answer.usage.output_tokens or len(answer.text) // 4)
    try:
        return parse_json_object(answer.text), cost, answer.usage.model
    except (ValueError, json.JSONDecodeError) as e:
        raise IdeaGenError(f"The model's answer was not JSON: {e}") from e


# ── idea_from_ref ──

def idea_schema() -> dict:
    return {"type": "OBJECT", "properties": {
        "title": _s("Working title, plain words"), "pitch": _s("One or two sentences: what the content shows and why"),
        "pillar": _s("A behavioural pillar from the list"), "emotion": _s("An emotion from the list"),
        "format": _s("The format"), "storyline": _s("The shape of the story"), "persona": _s("Who it is for"),
        "angle": _s("One angle code"),
        "hooks": {"type": "ARRAY", "items": _hook_item(), "description": f"{MIN_HOOKS} to {MAX_HOOKS} hook lines"}},
        "required": ["title", "pitch", "hooks"]}


def _task_parts(db: WMVDB, content_type: str, city: str, banned: list[str], hook_rules: str | None = None) -> list[str]:
    """The task section both idea prompts end with (fields to fill, vocab lists, hook rules, banned phrases)."""
    carousel = content_type == "carousel"
    shape = (f"storyline = one of: {', '.join(carousel_spec.SHAPES)}. format = one of: {', '.join(carousel_spec.MECHANICS)}."
             if carousel else
             "storyline = the shape of the story in a few words (ranking, myth-bust, quiz, ...). format = the video format.")
    parts = [
        "## Task",
        f"Write the idea for {writer.CITY_LABEL.get(city, 'Dubai')} audiences. Fill: title, pitch, pillar, emotion, format, "
        f"storyline, persona, angle ({ANGLE_CODES}) and {MIN_HOOKS} to {MAX_HOOKS} hook lines.",
        f"Pillar must be one of: {_names(db, 'pillar')}." if _names(db, "pillar") else "",
        f"Emotion must be one of: {_names(db, 'emotion')}." if _names(db, "emotion") else "",
        shape, hook_rules or _hook_rules(content_type),
        ("Do not reuse any of these source phrases or close paraphrases: "
         + ", ".join(json.dumps(p, ensure_ascii=False) for p in banned) + ".") if banned else "",
        "No emojis. Never say AI, download or exhibit. Only Instagram may be named. Never type a number of two or more digits.",
        "Return ONLY the JSON object.",
    ]
    return [p for p in parts if p != ""]


def _kind_phrase(content_type: str) -> str:
    return {"carousel": "an Instagram carousel", "reel": "a faceless Vox-style motion-graphics video"}.get(
        content_type, "either an Instagram carousel or a faceless motion-graphics video")


def build_idea_prompt(db: WMVDB, ref: dict, content_type: str, city: str) -> tuple[str, list[str]]:
    bp = ref["blueprint"]
    banned = banned_phrases_from_source((bp.get("hook") or {}).get("verbatim"), (bp.get("transcript") or {}).get("full"),
                                        (ref.get("meta") or {}).get("caption"))
    parts = [
        f"You are a senior content strategist for WMV (Where's My Vibe). Turn the reusable PATTERN of a proven reference "
        f"reel into ONE new idea for {_kind_phrase(content_type)}. You reuse the structure only: never its wording, story, "
        "examples, names, numbers or brand.",
        "", writer.structure_block(bp), "",
        brand.brand_markdown(), "", writer.PRODUCT_BLOCK, "",
        _brand_rules_block(), "", *_task_parts(db, content_type, city, banned),
    ]
    return "\n".join(parts), banned


def _save_idea(db: WMVDB, data: dict, banned: list[str], *, content_type: str, city: str, model: str, link: dict,
               progress: Callable[[str], None], match: bool = False, carried_by: str = "") -> tuple[int, str, int, list[str]]:
    """Validate the model's answer, store the idea (origin reel), link its source, score its hooks.
    Returns (idea_id, title, hook count, dropped lines)."""
    title = str(data.get("title") or "").strip()
    hooks, dropped = _clean_hooks(data.get("hooks"), banned)
    if not title or not hooks:
        raise IdeaGenError("The model gave no title or no usable hooks")
    fields = {k: str(data.get(k) or "").strip() for k in ("pitch", "pillar", "emotion", "format", "storyline", "persona", "angle")}
    progress("save")
    idea_id = ideas_store.create_idea(db, title, origin="reel", content_type=content_type, hooks=hooks[:MAX_HOOKS],
                                      extra={"source_city": city, "model": model,
                                             **({"match_reference": True} if match else {}),
                                             **({"carried_by": carried_by} if match and carried_by else {})}, **fields)
    ideas_store.link_reel(db, idea_id, **link)
    for hook in ideas_store.convert_hooks(ideas_store._loads(db.get_node(idea_id)["meta_json"])):  # noqa: SLF001
        hook_scores.ensure(db, hook["line"])
    return idea_id, title, len(hooks[:MAX_HOOKS]), dropped


def _job_options(payload: dict) -> tuple[str, str]:
    content_type = payload.get("content_type") if payload.get("content_type") in CONTENT_TYPES else "either"
    city = payload.get("city") if payload.get("city") in brand.CITIES else "dubai"
    return content_type, city


def run_idea_from_ref(db: WMVDB, payload: dict, gemini: GeminiLike | None = None,
                      progress: Callable[[str], None] = lambda _s: None) -> dict:
    store.ensure_schema(db)
    ref = store.get_ref(db, int(payload["ref_id"]))
    if ref is None or not ref.get("blueprint"):
        raise IdeaGenError(f"Reference {payload['ref_id']} has no blueprint yet")
    content_type, city = _job_options(payload)
    row = _ref_reel_row(db, ref, payload)
    meta = node_meta(row) if row is not None else {}
    if payload.get("city") not in brand.CITIES:  # no city asked for: the source's own, when it is one of ours
        city = source_city(meta) or city
    match = wants_match(meta, payload.get("match"))
    if match and content_type == "either":
        content_type = "reel"  # a video kept in its format stays a video
    gemini = gemini or get_gemini()
    sheet, pictures = _seen(db, row, gemini, progress) if match else (None, [])
    progress("prompt")
    if match:
        prompt, banned = build_video_match_prompt(db, content_type, city, row=row, blueprint=ref["blueprint"], sheet=sheet)
    else:
        prompt, banned = build_idea_prompt(db, ref, content_type, city)
    progress("write")
    data, cost, model = _ask(gemini, prompt, idea_schema(), "wmv_idea_from_ref", pictures)
    idea_id, title, n, dropped = _save_idea(db, data, banned, content_type=content_type, city=city, model=model,
                                            link={"ref_id": ref["id"]}, progress=progress, match=match,
                                            carried_by=(sheet or {}).get("carried_by", ""))
    return {"idea_id": idea_id, "ref_id": ref["id"], "title": title, "hooks": n, "dropped": dropped, "cost_usd": cost,
            "city": city, "match": match}


# ── idea_from_node (a post or reel that is already analysed in Reels: no video download) ──

NODE_FIELDS = (("hook_text", "Hook (opening line or cover)"), ("hook_type", "Hook type"), ("hook_description", "Why the hook works"),
               ("summary", "Summary"), ("target_audience", "Audience"), ("pacing", "Pacing"), ("niche", "Niche"),
               ("pillar", "Content pillar"), ("topic", "Topic"), ("category", "Category"), ("description", "Description"))
MAX_ANALYSIS_CHARS = 1500


def node_source_block(row: Any) -> str:
    """The stored analysis of a reel node as prompt text. Structure and patterns only; no creator name is included."""
    meta = node_meta(row)
    kind = "carousel/post" if is_post(meta) else "reel"
    lines = [f"## Stored analysis of the reference {kind} (structure only, never the words)"]
    lines += [f"{label}: {meta[key]}" for key, label in NODE_FIELDS if meta.get(key)]
    if meta.get("image_count"):
        lines.append(f"Slides/images: {meta['image_count']}")
    entities = ", ".join(str(e.get("name")) for e in meta.get("entities") or [] if isinstance(e, dict) and e.get("name"))
    if entities:
        lines.append(f"Topics and entities: {entities}")
    for section in meta.get("analysis") or []:
        if isinstance(section, dict) and section.get("text"):
            lines.append(f"### {section.get('name', 'analysis')}\n{str(section['text'])[:MAX_ANALYSIS_CHARS]}")
    return "\n".join(lines)


MATCH_ANALYSIS_CHARS = 6000
CITY_WORDS = {"bangalore": ("bangalore", "bengaluru"), "dubai": ("dubai",)}


def source_city(meta: dict) -> str | None:
    """The one WMV city the source is about (from its title, topic, summary, hook and entities), else None."""
    names = " ".join(str(e.get("name")) for e in meta.get("entities") or [] if isinstance(e, dict))
    text = " ".join(str(meta.get(k) or "") for k in ("topic", "summary", "hook_text", "niche", "target_audience")).lower()
    text = f"{text} {names.lower()}"
    found = [city for city, words in CITY_WORDS.items() if any(w in text for w in words)]
    return found[0] if len(found) == 1 else None


def wants_match(meta: dict, asked: Any) -> bool:  # noqa: ARG001 (meta kept for callers; posts and videos now agree)
    """Keep the source's format? An explicit choice wins; by default yes, for posts and for videos (the owner expects
    a piece made from a reel to be that reel's format in WMV's world, not a house explainer on its pattern)."""
    return bool(asked) if asked is not None else True


def _ref_reel_row(db: WMVDB, ref: dict, payload: dict) -> Any | None:
    """The analysed reel node behind a reference (its full analysis names the look; the blueprint abstracts it away)."""
    node_id = payload.get("fallback_node_id") or (ref.get("meta") or {}).get("reel_node_id")
    row = db.get_node(int(node_id)) if node_id else None
    if row is not None and row["type"] == "reel" and has_analysis(node_meta(row)):
        return row
    return find_analysed_node(db, ref["url"]) if ref.get("url") else None


VIDEO_MATCH_HOOK_RULES = (
    "Hooks (these replace the house hook rules): every hook is a version of the reference's OPENING LINE, re-aimed at "
    "this city and at going out. Keep its sentence shape, length and tone. Hook 1 is the closest version (reference "
    "\"So, how's your life in <place>?\" becomes \"So, how's your weekend in <city>?\"), and its `sub` is the reference's "
    "follow-up label adapted (reference \"Me in <place>:\" becomes \"Me in <city>:\"). The other hooks change the "
    "question, never the device, and all carry a `sub`. Do not write hooks of other types.")


def _seen(db: WMVDB, row: Any | None, gemini: GeminiLike, progress: Callable[[str], None]) -> tuple[dict | None, list]:
    """(look sheet, pictures to show) for a reference node: the model that writes the idea sees what the owner saw.
    Both are empty when the reference's pictures are not on this machine."""
    if row is None:
        return None, []
    progress("look")
    return look.ensure(db, row, gemini), look.media_parts(node_meta(row).get("shortcode"))


PICTURES_SHOWN = ("You are also shown the reference itself (its slides or frames, in order). Look at every one before "
                  "writing: the layout, the picture style and the text on screen are what you are keeping.")


def build_video_match_prompt(db: WMVDB, content_type: str, city: str, *, row: Any | None = None,
                             blueprint: dict | None = None, sheet: dict | None = None) -> tuple[str, list[str]]:
    """Format-faithful idea from a video: same opening device, beats, on-screen text devices, look and audio approach,
    moved to the city and to WMV's subject (going out, finding what is on)."""
    place = writer.CITY_LABEL.get(city, "Dubai")
    source = [match_source_block(row)] if row is not None else []
    if blueprint:
        source.append(writer.structure_block(blueprint).replace(
            "## Structural blueprint to reuse (structure only — never the words)", "## Beat timings of the reference"))
    parts = [
        "You are a senior content strategist for WMV (Where's My Vibe). The owner saved a reference reel and wants "
        "WMV's own version of THE SAME VIDEO: the same opening device, the same beats in the same order and number, the "
        "same on-screen text devices, the same visual treatment, the same length and the same audio approach (a reference "
        "with no voiceover gets no voiceover). Do not turn it into a house explainer: no narration added, no product "
        "walkthrough, no extra scenes, no abstraction of its pattern into a different story.",
        f"What changes: the place becomes {place} and the subject becomes WMV's world, going out in {place}: finding what "
        "is on, the group chat that cannot pick, plans saved and never used, the venue everyone ends up at, getting there. "
        f"Each scene's joke becomes a {place} going-out moment locals recognise at a glance, as specific as the "
        "reference's own. Write new jokes; never reuse the reference's, and never name or imitate the creator.",
        "Visual treatment: name it concretely in `format`, as an editor would brief it, including the exact style the "
        "reference borrows when the analysis names one (for example \"GTA San Andreas-style third-person game scenes with "
        "the HUD: minimap, health bar, wanted stars, money counter, subtitle text\"). That style name is a production note: "
        "allowed in format, pitch and storyline, never in a hook line.",
        "After the reference's last beat add only a short end card: payoff line, \"Tonight is allowed.\", wheresmyvibe.com.",
        *([PICTURES_SHOWN, "", look.block(sheet)] if sheet else []),
        "", *source, "",
        brand.brand_markdown(), "", writer.PRODUCT_BLOCK, "",
        _brand_rules_block(), "", *_task_parts(db, content_type, city, [], VIDEO_MATCH_HOOK_RULES),
        "In the pitch, say plainly which format is kept and list the beats in order with what each one shows and the "
        "on-screen text it carries. The storyline names that format.",
    ]
    return "\n".join(parts), []


def match_source_block(row: Any) -> str:
    """The stored analysis in full, for a format-faithful idea or script (the default block cuts each section short)."""
    meta = node_meta(row)
    lines = [f"## The reference {'post' if is_post(meta) else 'reel'} (keep its format; the words and the brand change)"]
    lines += [f"{label}: {meta[key]}" for key, label in NODE_FIELDS if meta.get(key)]
    if meta.get("image_count"):
        lines.append(f"Slides/images: {meta['image_count']}")
    for section in meta.get("analysis") or []:
        if isinstance(section, dict) and section.get("text") and section.get("name") != "audit":
            lines.append(f"### {section.get('name', 'analysis')}\n{str(section['text'])[:MATCH_ANALYSIS_CHARS]}")
    return "\n".join(lines)


def carried_rules(sheet: dict | None, place: str) -> list[str]:
    """What must be kept, by what carries the reference (the look sheet's `carried_by`)."""
    carried = (sheet or {}).get("carried_by")
    if carried == "pictures":
        return [
            "THIS REFERENCE IS CARRIED BY ITS PICTURES. WMV's version is the same picture format: the same number of "
            "slides in the same order, the same grid on every slide, and the same picture style, with every picture made "
            f"new for {place}. A version made of text slides is a failure, however good the copy.",
            f"What changes is the subject: each slide's picture becomes a {place} going-out moment (finding what is on, the "
            "group chat that cannot pick, getting there, the venue everyone ends up at), as specific as the reference's own. "
            "The last slide becomes the WMV close.",
            "A borrowed style (a game cover, a film poster, another product's screen) is copied as a style with WMV's own "
            "words. Name it concretely in `format` as a production note; never put the other brand's name or logo in a "
            "hook or on a slide.",
            "In the pitch, after naming the format, list every slide in order as: its grid, then what each panel's picture "
            "shows and the few words laid over it.",
        ]
    if carried == "design":
        return ["THIS REFERENCE IS CARRIED BY ITS DESIGN (its layout and lettering). Keep that layout slide for slide and "
                "describe it concretely in `format`, so the designer can match it. Only the subject and the words change."]
    if carried == "words":
        return ["This reference is carried by its words. Keep its slide count, its order and the shape of its opening line; "
                "write every line new."]
    return []


def build_match_prompt(db: WMVDB, row: Any, content_type: str, city: str, sheet: dict | None = None) -> tuple[str, list[str]]:
    """Format-faithful idea: the same kind of content, slide for slide, with WMV's own data, words and brand.
    `sheet` is the look sheet (look.py): it decides what "the same" means for this reference."""
    meta = node_meta(row)
    banned = banned_phrases_from_source(meta.get("hook_text"), "", None)
    kind = "post" if is_post(meta) else "reel"
    parts = [
        f"You are a senior content strategist for WMV (Where's My Vibe). The owner saved a reference {kind} and wants "
        f"WMV's own version of THE SAME FORMAT as {_kind_phrase(content_type)}: the same kind of content, the same "
        "slide-by-slide structure and the same job for the viewer. Do not turn it into a different format (no quiz, "
        "story or opinion piece in place of a guide; no abstraction of its pattern).",
        "What changes: every word is new, the brand is WMV's, and the content is WMV's own (for a dated event guide: "
        f"real {writer.CITY_LABEL.get(city, 'Dubai')} events from WMV's data for the coming weekend, sorted by vibe "
        "instead of the reference's own tags). Never name or imitate the creator and never reuse its events, names or numbers.",
        *carried_rules(sheet, writer.CITY_LABEL.get(city, "Dubai")),
        *([PICTURES_SHOWN, "", look.block(sheet)] if sheet else []),
        "", match_source_block(row), "",
        brand.brand_markdown(), "", writer.PRODUCT_BLOCK, "",
        _brand_rules_block(), "", *_task_parts(db, content_type, city, banned),
        "In the pitch, say plainly which format is kept and list the slide plan in order (for example: cover, one "
        "table slide per day, one featured pick, close). The storyline names that format.",
    ]
    return "\n".join(parts), banned


def build_node_prompt(db: WMVDB, row: Any, content_type: str, city: str, match: bool = False,
                      sheet: dict | None = None) -> tuple[str, list[str]]:
    if match and not is_post(node_meta(row)):
        return build_video_match_prompt(db, content_type, city, row=row, sheet=sheet)
    if match:
        return build_match_prompt(db, row, content_type, city, sheet)
    meta = node_meta(row)
    texts = [str(a.get("text") or "") for a in meta.get("analysis") or [] if isinstance(a, dict)]
    banned = banned_phrases_from_source(meta.get("hook_text"), " ".join(texts), meta.get("description"))
    parts = [
        f"You are a senior content strategist for WMV (Where's My Vibe). Turn the reusable PATTERN of a proven reference "
        f"{'post' if is_post(meta) else 'reel'} into ONE new idea for {_kind_phrase(content_type)}. Take the transferable "
        "pattern only: never copy its wording, story, examples, names, numbers or brand, and never name or imitate the creator.",
        "", node_source_block(row), "",
        brand.brand_markdown(), "", writer.PRODUCT_BLOCK, "",
        _brand_rules_block(), "", *_task_parts(db, content_type, city, banned),
    ]
    return "\n".join(parts), banned


def run_idea_from_node(db: WMVDB, payload: dict, gemini: GeminiLike | None = None,
                       progress: Callable[[str], None] = lambda _s: None) -> dict:
    store.ensure_schema(db)
    node_id = int(payload["reel_node_id"])
    row = db.get_node(node_id)
    if row is None or row["type"] != "reel" or not has_analysis(node_meta(row)):
        raise IdeaGenError(f"Reel node {node_id} has no stored analysis")
    meta = node_meta(row)
    content_type, city = _job_options(payload)
    if payload.get("city") not in brand.CITIES:  # no city asked for: the source's own, when it is one of ours
        city = source_city(meta) or city
    match = wants_match(meta, payload.get("match"))
    if match and content_type == "either":
        content_type = "carousel" if is_post(meta) else "reel"  # kept in its format: a post stays a carousel, a video a video
    gemini = gemini or get_gemini()
    sheet, pictures = _seen(db, row, gemini, progress) if match else (None, [])
    progress("prompt")
    prompt, banned = build_node_prompt(db, row, content_type, city, match, sheet)
    progress("write")
    data, cost, model = _ask(gemini, prompt, idea_schema(), "wmv_idea_from_node", pictures)
    carried = (sheet or {}).get("carried_by", "")
    idea_id, title, n, dropped = _save_idea(db, data, banned, content_type=content_type, city=city, model=model,
                                            link={"reel_node_id": node_id}, progress=progress, match=match, carried_by=carried)
    return {"idea_id": idea_id, "reel_node_id": node_id, "title": title, "hooks": n, "dropped": dropped, "cost_usd": cost,
            "city": city, "match": match, "carried_by": carried, "saw_pictures": len(pictures)}


# ── hooks_more ──

def hooks_schema(n: int) -> dict:
    return {"type": "OBJECT", "properties": {"hooks": {"type": "ARRAY", "items": _hook_item(),
                                                       "description": f"{n} new hook lines"}}, "required": ["hooks"]}


def build_hooks_prompt(idea: dict, n: int) -> str:
    return "\n".join([
        "You are a senior hook writer for WMV (Where's My Vibe). Write new hook lines for this idea.",
        "", "## The idea", ideas_store.describe(idea), "",
        brand.brand_markdown(), "", _brand_rules_block(), "",
        "## Task",
        f"Write exactly {n} new hook lines. Each must differ in approach from the existing ones and from each other; "
        "do not reword an existing hook.",
        _hook_rules(idea["content_type"]),
        "No emojis. Never say AI, download or exhibit. Only Instagram may be named. Never type a number of two or more digits.",
        'Return ONLY the JSON object {"hooks": [{"type", "line", "sub"}]}.',
    ])


def run_hooks_more(db: WMVDB, payload: dict, gemini: GeminiLike | None = None,
                   progress: Callable[[str], None] = lambda _s: None) -> dict:
    from . import idea_service

    idea_id, n = int(payload["idea_id"]), max(1, min(int(payload.get("n") or 5), MAX_NEW_HOOKS))
    idea_service.feature_row(db, idea_id)
    idea = ideas_store.to_public(db.get_node(idea_id))
    progress("write")
    data, cost, _model = _ask(gemini or get_gemini(), build_hooks_prompt(idea, n), hooks_schema(n), "wmv_hooks_more")
    existing = {hook_scores.norm(h["line"]) for h in idea["hooks"]}
    fresh, dropped = _clean_hooks(data.get("hooks"), [])
    added, skipped = [], list(dropped)
    for hook in fresh[:n]:
        if hook_scores.norm(hook["line"]) in existing:
            skipped.append(hook["line"])
            continue
        existing.add(hook_scores.norm(hook["line"]))
        added.append(idea_service.add_hook(db, idea_id, hook["line"], hook["type"], hook["sub"]))
    return {"idea_id": idea_id, "added": added, "skipped": skipped, "cost_usd": cost}



# ── idea_breakdown (fill the empty breakdown fields of a made idea) ──

BREAKDOWN_NODE_FIELDS = {"pillar": "pillar", "emotion": "emotion", "persona": "persona", "angle": "angle"}
BREAKDOWN_PHRASE_FIELDS = ("format", "storyline")
BREAKDOWN_FIELDS = ("pillar", "emotion", "format", "storyline", "persona", "angle")
PHRASE_MAX = 59  # "under 60 characters"
BREAKDOWN_NODE_LIMIT = 150
BREAKDOWN_SCRIPT_LINES = 20


def empty_breakdown_fields(idea: dict) -> list[str]:
    """The breakdown fields a person has not filled, in display order."""
    return [f for f in BREAKDOWN_FIELDS if not str(idea.get(f) or "").strip()]


def _node_titles(db: WMVDB, node_type: str) -> list[str]:
    rows = db.conn.execute("SELECT title FROM nodes WHERE type=? AND status NOT IN ('killed','rejected') "
                           "ORDER BY title LIMIT ?", (node_type, BREAKDOWN_NODE_LIMIT)).fetchall()
    return [r["title"] for r in rows]


def breakdown_schema(fields: list[str]) -> dict:
    return {"type": "OBJECT", "properties": {f: _s(f"The {f}") for f in fields}, "required": list(fields)}


def _script_text(db: WMVDB, idea_id: int) -> str:
    newest = store.list_scripts(db, idea_id=idea_id, limit=1)
    script = store.get_script(db, newest[0]["id"], with_versions=False) if newest else None
    lines = (script or {}).get("draft", {}).get("lines") or []
    rows = []
    for line in lines[:BREAKDOWN_SCRIPT_LINES]:
        said = str(line.get("say") or "").strip() if isinstance(line, dict) else ""
        shown = str(line.get("on_screen") or "").strip() if isinstance(line, dict) else ""
        if said or shown:
            rows.append(f"- {said}" + (f" [on screen: {shown}]" if shown else ""))
    return "\n".join(rows)


def build_breakdown_prompt(db: WMVDB, idea: dict, fields: list[str], script_text: str) -> str:
    asks = []
    for field_name in fields:
        if field_name in BREAKDOWN_NODE_FIELDS:
            names = "; ".join(_node_titles(db, BREAKDOWN_NODE_FIELDS[field_name]))
            asks.append(f"{field_name}: exactly one of these names, copied as written: {names}")
        else:
            asks.append(f"{field_name}: a short phrase of at most {PHRASE_MAX} characters")
    return "\n".join([
        "You are a content strategist for WMV (Where's My Vibe). A piece of content already exists for this idea. Read it and "
        "fill ONLY the breakdown fields listed under Task, describing what the content already does.",
        "", "## The idea", ideas_store.describe(idea),
        *(["", "## Its script", script_text] if script_text else []), "",
        "## Task", *asks,
        "Do not invent new names for the name lists. No emojis. Return ONLY a JSON object with those keys.",
    ])


def _canonical(db: WMVDB, field_name: str, value: Any) -> str | None:
    """The title of the mind-map node a model answer names (title, any letter case, or an angle code), else None."""
    text = str(value or "").strip()
    node_id = ideas_store.resolve_node(db, BREAKDOWN_NODE_FIELDS[field_name], text) if text else None
    if node_id is None and text:
        wanted = text.lower()
        return next((t for t in _node_titles(db, BREAKDOWN_NODE_FIELDS[field_name]) if t.lower() == wanted), None)
    return str(db.get_node(node_id)["title"]) if node_id is not None else None


def _phrase(value: Any) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= PHRASE_MAX:
        return text
    return text[:PHRASE_MAX].rsplit(" ", 1)[0].rstrip(" ,;:-") if " " in text[:PHRASE_MAX] else text[:PHRASE_MAX]


def accept_breakdown(db: WMVDB, data: dict, fields: list[str]) -> tuple[dict, list[str]]:
    """(values to write, fields the answer could not fill). Node fields must name an existing mind-map node."""
    wanted, skipped = {}, []
    for field_name in fields:
        value = _canonical(db, field_name, data.get(field_name)) if field_name in BREAKDOWN_NODE_FIELDS \
            else _phrase(data.get(field_name))
        if value:
            wanted[field_name] = value
        else:
            skipped.append(field_name)
    return wanted, skipped


def run_idea_breakdown(db: WMVDB, payload: dict, gemini: GeminiLike | None = None,
                       progress: Callable[[str], None] = lambda _s: None) -> dict:
    """Fill the empty breakdown fields of one idea; a field a person filled is never changed (re-checked when saving)."""
    from . import idea_service

    idea_id = int(payload["idea_id"])
    idea_service.feature_row(db, idea_id)
    idea = ideas_store.to_public(db.get_node(idea_id))
    fields = empty_breakdown_fields(idea)
    if not fields:
        return {"idea_id": idea_id, "filled": {}, "skipped": [], "cost_usd": 0.0, "note": "nothing is empty"}
    progress("write")
    prompt = build_breakdown_prompt(db, idea, fields, _script_text(db, idea_id))
    data, cost, _model = _ask(gemini or get_gemini(), prompt, breakdown_schema(fields), "wmv_idea_breakdown")
    wanted, skipped = accept_breakdown(db, data, fields)
    current = ideas_store.to_public(db.get_node(idea_id))
    patch = {k: v for k, v in wanted.items() if not str(current.get(k) or "").strip()}
    if patch:
        ideas_store.update_idea(db, idea_id, patch)
    return {"idea_id": idea_id, "filled": patch, "skipped": skipped, "cost_usd": cost}


def ideas_missing_breakdown(db: WMVDB) -> list[dict]:
    """Made (or posted) ideas with at least one empty breakdown field: [{id, code, empty: [...]}]."""
    return [{"id": i["id"], "code": i["code"], "empty": empty_breakdown_fields(i)}
            for i in ideas_store.list_ideas(db, limit=10_000)
            if i["stage"] in ("made", "posted") and empty_breakdown_fields(i)]
