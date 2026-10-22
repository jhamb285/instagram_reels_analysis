"""What the mind map shows: 7 categories over the 15 stored node types (a display layer, no schema change).

Stored types stay as they are because idea discovery, the importers and the writer need their distinctions
(story-shape structures vs formats, persona × angle, live hooks). The map, the legend and the clean-up page
group them like a content OS would: a few things you browse (categories) and a few you filter by (facets).

- Content = idea + story_thread + script (one pipeline, the stage is a badge)
- Format = format + structure groups (what's on screen, the story shape, the type of opening)
- Hook = hook + live_hook
- persona, enemy and style are filters/tags, not dots; attention/CTA structure groups are reel tags
"""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict, dataclass

from .db import GRAVEYARD_STATUSES, NODE_TYPES, WMVDB
from .taxonomy import ATTENTION, CTA, HOOK, REEL_FORMAT, STORY_SHAPE


@dataclass(frozen=True)
class Category:
    key: str
    label: str
    colour: str
    definition: str
    lane: int  # column in the Lanes view, left to right


CATEGORIES: tuple[Category, ...] = (
    Category("content", "Content", "#fb923c",
             "What WMV makes or plans to make: ideas, founder story threads and scripts.", 0),
    Category("angle", "Angle", "#f4c430", "One of WMV's arguments for why the app matters (A1–A12).", 1),
    Category("pillar", "Pillar", "#a78bfa", "A psychology principle a video leans on, e.g. FOMO, loss aversion.", 2),
    Category("emotion", "Emotion", "#f472b6", "The feeling a video should leave the viewer with, e.g. relief.", 2),
    Category("hook", "Hook", "#4ade80",
             "An opening line: the first 1–3 seconds. Live hooks quote a live number from the app.", 3),
    Category("format", "Format", "#22d3ee",
             "How a video is built: what's on screen, the story shape and the type of opening.", 4),
    Category("reel", "Reel", "#94a3b8", "A reference reel you sent to Kronus, analysed.", 5),
)
LANES = ("Content", "Angle", "Why it works", "Hook", "Format", "Reel")

_DIRECT = {"pillar": "pillar", "emotion": "emotion", "angle": "angle", "hook": "hook", "live_hook": "hook",
           "reel": "reel", "format": "format", "idea": "content", "story_thread": "content", "script": "content"}
_SUB = {"live_hook": "live number", "idea": "idea", "story_thread": "thread", "script": "script"}
_STRUCTURE_SUB = {STORY_SHAPE: "story shape", HOOK: "hook type"}
TAG_ONLY_TYPES = ("persona", "enemy", "style", "creator_ref")  # filters / panel tags, never dots

# Filter bar: (key, label, stored types | None, category | None)
FACETS = (
    {"key": "why", "label": "Why it works", "types": ["pillar", "emotion"]},
    {"key": "who", "label": "Who it's for", "types": ["persona"]},
    {"key": "against", "label": "Against", "types": ["enemy"]},
    {"key": "how", "label": "How it's built", "category": "format"},
)
# Side-panel tag rows: a neighbour belongs to a row by category, or by stored type when it has no category.
TAG_GROUPS = (
    {"label": "For", "types": ["persona"]},
    {"label": "Why it works", "categories": ["pillar", "emotion"]},
    {"label": "Against", "types": ["enemy"]},
    {"label": "How it's built", "categories": ["format"]},
    {"label": "Keeps attention", "types": ["structure"]},
    {"label": "Styled as", "types": ["style"]},
)


def classify(node_type: str, meta: dict | None) -> tuple[str | None, str]:
    """(category key or None if never a dot, sub-label shown as a badge)."""
    meta = meta or {}
    if node_type == "structure":
        kind = meta.get("kind")
        if kind in (ATTENTION, CTA):
            return None, "reel tag"
        return "format", _STRUCTURE_SUB.get(kind, "blueprint" if not kind else kind.replace("_", " "))
    if node_type == "format":
        return "format", "on screen" if meta.get("kind") == REEL_FORMAT else "WMV series"
    return _DIRECT.get(node_type), _SUB.get(node_type, "")


def _metas(db: WMVDB, ids: list[int]) -> dict[int, dict]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    return {r["id"]: json.loads(r["meta_json"] or "{}")
            for r in db.conn.execute(f"SELECT id, meta_json FROM nodes WHERE id IN ({marks})", ids)}


def annotate(db: WMVDB, nodes: list[dict]) -> list[dict]:
    """Add `cat` and `sub` to node dicts (in place) from their type and stored meta."""
    metas = _metas(db, [n["id"] for n in nodes])
    for node in nodes:
        node["cat"], node["sub"] = classify(node["type"], node.get("meta") or metas.get(node["id"]))
    return nodes


def category_of_type(node_type: str) -> str:
    """The category label a stored type mostly belongs to (for grouping the clean-up dropdown)."""
    if node_type in TAG_ONLY_TYPES:
        return "Filters and tags"
    key = "format" if node_type == "structure" else _DIRECT.get(node_type)
    return next((c.label for c in CATEGORIES if c.key == key), "Filters and tags")


def summary(db: WMVDB) -> dict:
    """Categories with live counts, plus the facets and tag groups the map uses."""
    counts: Counter[str] = Counter()
    graveyard = ",".join("?" * len(GRAVEYARD_STATUSES))
    for r in db.conn.execute(f"SELECT type, meta_json FROM nodes WHERE status NOT IN ({graveyard})",
                             GRAVEYARD_STATUSES):
        cat, _ = classify(r["type"], json.loads(r["meta_json"] or "{}"))
        if cat:
            counts[cat] += 1
    return {"categories": [{**asdict(c), "count": counts[c.key]} for c in CATEGORIES],
            "lanes": list(LANES), "facets": list(FACETS), "tag_groups": list(TAG_GROUPS),
            "tag_only_types": list(TAG_ONLY_TYPES), "node_types": list(NODE_TYPES)}
