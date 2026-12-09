"""Ideas as the building block: the reads and writes behind the idea API (ideas_routes.py).

`ideas_store` owns the idea fields; this module adds what the page needs on top: filtered lists with hook scores
and counts, facets for the filter dropdowns, the one-idea detail (hooks with scores, scripts, outputs, source reel
with its blueprint summary, mind-map links) and the hook writes that keep `hook_scores` in step.
"""
from __future__ import annotations

from collections import Counter
from typing import Any

from . import hook_scores, ideas_store, store
from .db import WMVDB

FILTER_KEYS = ("q", "content_type", "stage", "pillar", "emotion", "format", "storyline", "series", "origin")
FACET_KEYS = ("content_type", "stage", "pillar", "emotion", "format", "storyline", "series", "origin")
EDITABLE_FIELDS = ("title", "pitch", "content_type", "pillar", "emotion", "format", "storyline", "series", "persona",
                   "angle", "city_scope", "notes", "stage")
CITIES = ("dubai", "bangalore")


class IdeaNotFound(LookupError):
    """No feature idea has this id."""


class IdeaConflict(ValueError):
    """The change is refused because of the idea's state (for example it has outputs)."""


def feature_row(db: WMVDB, idea_id: int) -> Any:
    store.ensure_schema(db)
    row = db.get_node(idea_id)
    if row is None or not ideas_store.is_feature_idea(row):
        raise IdeaNotFound(f"Idea {idea_id} not found")
    return row


# ── list ──

def _scores(db: WMVDB) -> dict[str, float | None]:
    return {r["norm_line"]: r["score"] for r in db.conn.execute("SELECT norm_line, score FROM hook_scores")}


def _count_by_idea(db: WMVDB, table: str) -> dict[int, int]:
    rows = db.conn.execute(f"SELECT idea_id, COUNT(*) AS n FROM {table} WHERE idea_id IS NOT NULL GROUP BY idea_id")
    return {int(r["idea_id"]): int(r["n"]) for r in rows}


def best_score(idea: dict, scores: dict[str, float | None]) -> float | None:
    found = [scores.get(hook_scores.norm(h["line"])) for h in idea["hooks"]]
    found = [s for s in found if s is not None]
    return max(found) if found else None


def _in_city(idea: dict, city: str) -> bool:
    scope = [c.strip().lower() for c in idea["city_scope"].split(",") if c.strip()]
    return not scope or city.lower() in scope


def list_v2(db: WMVDB, filters: dict | None = None, city: str | None = None, limit: int = 500) -> list[dict]:
    """Feature ideas in the public shape, newest number first, each with `best_hook_score` and `counts`."""
    store.ensure_schema(db)
    wanted = {k: v for k, v in (filters or {}).items() if k in FILTER_KEYS and v not in (None, "")}
    ideas = ideas_store.list_ideas(db, wanted, limit=10_000)
    if city:
        ideas = [i for i in ideas if _in_city(i, city)]
    scores = _scores(db)
    scripts, outputs = _count_by_idea(db, "scripts"), _count_by_idea(db, "idea_outputs")
    pieces, posted = _piece_counts(db)
    for idea in ideas:
        idea["best_hook_score"] = best_score(idea, scores)
        idea["counts"] = {"scripts": scripts.get(idea["id"], 0), "outputs": outputs.get(idea["id"], 0),
                          "hooks": len(idea["hooks"]), "pieces": len(pieces.get(idea["id"], ())),
                          "posted": len(posted.get(idea["id"], ()))}
    return ideas[:limit]


def _piece_counts(db: WMVDB) -> tuple[dict[int, set], dict[int, set]]:
    """Content pieces per idea (one per piece number; rows without one count singly) and the posted ones."""
    from . import publish  # late: publish imports library, which imports ideas_store

    posts = publish.posts_by_item(db)
    pieces: dict[int, set] = {}
    posted: dict[int, set] = {}
    for row in ideas_store.list_outputs(db):
        piece = row.get("seq") or f"row{row['id']}"
        pieces.setdefault(row["idea_id"], set()).add(piece)
        post = publish.post_for_output(posts, row["kind"], row["key"], row.get("city", ""))
        if post and post.get("status") == "published":
            posted.setdefault(row["idea_id"], set()).add(piece)
    return pieces, posted


def facets(db: WMVDB) -> dict[str, list[dict]]:
    """Distinct values with counts for each filter dropdown, most used first."""
    store.ensure_schema(db)
    ideas = ideas_store.list_ideas(db, {}, limit=10_000)
    out: dict[str, list[dict]] = {}
    for key in FACET_KEYS:
        counts = Counter(i[key] for i in ideas if i[key])
        if key == "content_type":
            counts.update({c: 0 for c in ideas_store.CONTENT_TYPES if c not in counts})
        if key == "stage":
            counts.update({s: 0 for s in ideas_store.STAGES if s not in counts})
        out[key] = [{"value": v, "count": n} for v, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    out["city"] = [{"value": c, "count": sum(1 for i in ideas if _in_city(i, c))} for c in CITIES]
    return out


# ── one idea ──

def hook_view(db: WMVDB, hook: dict) -> dict:
    return {**hook, "score": hook_scores.get(db, hook["line"])}


def _blueprint_summary(ref: dict | None) -> dict | None:
    blueprint = (ref or {}).get("blueprint") or {}
    if not blueprint:
        return None
    hook, pattern = blueprint.get("hook") or {}, blueprint.get("transferablePattern") or {}
    return {"hook_type": hook.get("type", ""), "hook_why_it_works": hook.get("whyItWorks", ""),
            "pattern": pattern.get("summary", ""), "pattern_why_it_works": pattern.get("whyItWorks") or [],
            "structure_template": pattern.get("structureTemplate") or [], "format": blueprint.get("format", ""),
            "duration_seconds": blueprint.get("durationSeconds")}


def _source_detail(db: WMVDB, source: dict | None, ref_id: int | None) -> dict | None:
    from . import reels

    if source is None:
        return None
    ref = store.get_ref(db, int(ref_id)) if ref_id else None
    node = source.get("reel_node")
    shortcode = None
    if node:
        row = db.get_node(node["id"])
        meta = ideas_store._loads(row["meta_json"]) if row is not None else {}  # noqa: SLF001
        shortcode = meta.get("shortcode")
        node = {**node, "url": meta.get("url"), "shortcode": shortcode, "thumb": reels.thumb_url(shortcode)}
    elif ref:
        shortcode = (ref.get("meta") or {}).get("shortcode")
    from . import look

    sheet = look.get(db, shortcode) or {}
    return {"reel_node": node, "ref": source.get("ref"), "thumb": reels.thumb_url(shortcode),
            "blueprint": _blueprint_summary(ref),
            # the original's own slides (or frames), shown beside what was made from it, and what the look sheet said
            "ref_slides": reels.ref_urls(shortcode),
            "look": {k: sheet.get(k) for k in ("carried_by", "why", "borrowed_style", "picture_style")} if sheet else None}


def detail(db: WMVDB, idea_id: int) -> dict:
    """The idea page: fields, hooks with scores, scripts, outputs, source reel (+ blueprint summary), mind-map links."""
    feature_row(db, idea_id)
    idea = ideas_store.get_idea(db, idea_id)
    scores = _scores(db)
    idea["hooks"] = [hook_view(db, h) for h in idea["hooks"]]
    idea["best_hook_score"] = best_score(idea, scores)
    idea["counts"] = {"scripts": len(idea["scripts"]), "outputs": len(idea["outputs"])}
    idea["source"] = _source_detail(db, idea["source"], idea["ref_id"])
    from . import builds  # late: builds imports library, which imports ideas_store

    builds.annotate_idea(db, idea)
    return idea


# ── writes ──

def create(db: WMVDB, fields: dict) -> int:
    """A manual idea. `fields` may hold the editable fields, `hooks` (strings or {line, type, sub}) and `city_scope`."""
    title = str(fields.get("title") or "").strip()
    if not title:
        raise ideas_store.IdeaError("An idea needs a title")
    values = {k: v for k, v in fields.items() if k in EDITABLE_FIELDS and k != "title"}
    idea_id = ideas_store.create_idea(db, title, origin="manual", hooks=fields.get("hooks") or [], **values)
    for hook in ideas_store.convert_hooks(ideas_store._loads(db.get_node(idea_id)["meta_json"])):  # noqa: SLF001
        hook_scores.ensure(db, hook["line"])
    return idea_id


def patch(db: WMVDB, idea_id: int, fields: dict) -> bool:
    feature_row(db, idea_id)
    unknown = set(fields) - set(EDITABLE_FIELDS)
    if unknown:
        raise ideas_store.IdeaError(f"Cannot edit {sorted(unknown)}")
    return ideas_store.update_idea(db, idea_id, fields)


def soft_delete(db: WMVDB, idea_id: int, force: bool = False) -> dict:
    """Retire an idea (status rejected: it leaves every list, scripts and files stay). Refused when pieces were made
    from it unless `force`."""
    feature_row(db, idea_id)
    outputs = len(ideas_store.list_outputs(db, idea_id))
    if outputs and not force:
        raise IdeaConflict(f"Idea {idea_id} has {outputs} output(s) in the Library; retire it with force=1")
    ideas_store.update_idea(db, idea_id, {"status": "rejected"})
    return {"ok": True, "id": idea_id, "status": "rejected", "outputs": outputs}


def add_hook(db: WMVDB, idea_id: int, line: str, type: str = "", sub: str = "") -> dict:  # noqa: A002
    feature_row(db, idea_id)
    hook = ideas_store.add_hook(db, idea_id, line, type, sub)
    hook_scores.ensure(db, hook["line"])
    return hook_view(db, hook)


def update_hook(db: WMVDB, idea_id: int, hook_id: str, patch_: dict) -> dict:
    feature_row(db, idea_id)
    hook = ideas_store.update_hook(db, idea_id, hook_id, patch_)
    hook_scores.ensure(db, hook["line"])
    return hook_view(db, hook)


def delete_hook(db: WMVDB, idea_id: int, hook_id: str) -> list[dict]:
    feature_row(db, idea_id)
    ideas_store.delete_hook(db, idea_id, hook_id)
    return hooks_of(db, idea_id)


def star_hook(db: WMVDB, idea_id: int, hook_id: str) -> list[dict]:
    feature_row(db, idea_id)
    hooks = ideas_store.star_hook(db, idea_id, hook_id)
    return [hook_view(db, h) for h in hooks]


def hooks_of(db: WMVDB, idea_id: int) -> list[dict]:
    meta = ideas_store._loads(feature_row(db, idea_id)["meta_json"])  # noqa: SLF001
    return [hook_view(db, h) for h in ideas_store.convert_hooks(meta)]
