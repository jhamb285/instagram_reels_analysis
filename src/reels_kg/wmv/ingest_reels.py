"""Read-only import of the saved reels (+ their main structural entities) from the Kronus brain DB.

Opens the source with a `mode=ro` URI, so it can never write to it. Safe to re-run: reel nodes
are matched by shortcode, then url, so a newer source DB adds new reels and refreshes the old
ones. Reels Kronus saved but never analysed (status != 'extracted') land in `pending_links`.
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from . import config, reels, taxonomy
from .db import WMVDB, normalize_title
from .regroup import add_reel_tags, upsert_group

# reel_entities.entity_type → WMV node type. Only structural "how the reel works" entities
# become nodes; topics/tools/people stay in reels-kg (but appear in each reel's top entities).
# taxonomy.place folds each one into a group node (or a tag on the reel); see taxonomy.py.
ENTITY_TYPE_MAP = {
    "hook_type": "structure", "hook_pattern": "structure", "content_formula": "structure",
    "narrative_arc": "structure", "retention_mechanic": "structure", "virality_trigger": "structure",
    "pacing_style": "structure", "cta_type": "structure", "content_format": "format",
}
# Categorization fields carried onto the reel node.
CATEGORY_FIELDS = ("hook_description", "hook_rating", "target_audience", "pacing", "visual_quality",
                   "has_face", "has_call_to_action", "description")
# Analysis sections shown in the side panel, in reading order (categorize/display_name_gen are folded into meta).
ANALYSIS_SECTIONS = ("transcript", "temporal", "audit", "content_dna", "carousel_structure", "carousel_visual",
                     "quality", "audio_describe", "audio_strategy")
TOP_ENTITIES = 12
NOISY_ENTITY_TYPES = ("text_overlay",)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```\s*$")


def open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _col(row: sqlite3.Row, key: str) -> Any:
    return row[key] if key in row.keys() else None


def _json(raw: Any) -> Any:
    if not raw:
        return {}
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(_FENCE.sub("", raw.strip()))
    except ValueError:
        return {}


def _first_path(raw: str | None) -> str | None:
    """local_path is a file, a folder, or (carousels) a JSON list of image paths."""
    if not raw:
        return None
    if raw.lstrip().startswith("["):
        paths = _json(raw)
        return str(paths[0]) if isinstance(paths, list) and paths else None
    return raw


def _plain(text: str, limit: int) -> str:
    text = re.sub(r"[*#`>_]+", "", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def _salvage(text: str) -> dict:
    """Top-level string/number fields from JSON that was cut off mid-way (Gemini hit its token limit)."""
    out: dict[str, Any] = {}
    for m in re.finditer(r'"(\w+)"\s*:\s*(?:"((?:[^"\\]|\\.)*)"|(-?\d+(?:\.\d+)?)|(true|false))', text):
        key, string, number, flag = m.groups()
        if key in out:
            continue
        if string is not None:
            try:
                out[key] = json.loads(f'"{string}"')
            except ValueError:
                out[key] = string
        elif number is not None:
            out[key] = float(number) if "." in number else int(number)
        else:
            out[key] = flag == "true"
    return out


def _section_json(text: str | None) -> dict:
    if not text:
        return {}
    data = _json(text)
    return data if isinstance(data, dict) and data else _salvage(text)


def _analysis(raw: Any) -> tuple[dict[str, str], dict, dict]:
    """(section → text, parsed content_dna, parsed categorize section) from analysis_json."""
    data = _json(raw)
    sections = (data.get("sections") if isinstance(data, dict) else None) or {}

    def text_of(name: str) -> str | None:
        sec = sections.get(name)
        text = sec.get("text") if isinstance(sec, dict) else sec if isinstance(sec, str) else None
        return _FENCE.sub("", text.strip()) if text and text.strip() else None

    out = {name: t for name in ANALYSIS_SECTIONS if (t := text_of(name))}
    return out, _section_json(out.get("content_dna")), _section_json(text_of("categorize"))


def _categorization(column: Any, section: dict) -> dict:
    """The categorization column, with blanks filled from the analysis' categorize section.

    Many rows have an all-empty column (the old parser failed) while the section holds the real answer.
    """
    col = _json(column)
    col = col if isinstance(col, dict) else {}
    return {**section, **{k: v for k, v in col.items() if v not in ("", 0, None, [], False)}}


def _summary(cat: dict, dna: dict, analysis: dict[str, str]) -> str:
    if cat.get("description"):
        return _plain(cat["description"], 280)
    hook = dna.get("hook") if isinstance(dna.get("hook"), dict) else {}
    hook_type = hook.get("type")
    bits = [dna.get("topic"), dna.get("niche"), f"{hook_type.replace('_', ' ')} hook" if hook_type else None]
    head = " · ".join(str(b) for b in bits if b)
    return head or _plain(analysis.get("audit", ""), 280)


def reel_meta(row: sqlite3.Row, entities: list[dict]) -> dict:
    analysis, dna, cat_section = _analysis(_col(row, "analysis_json"))
    cat = _categorization(_col(row, "categorization"), cat_section)
    hook = dna.get("hook") if isinstance(dna.get("hook"), dict) else {}
    meta: dict[str, Any] = {
        "url": row["url"], "shortcode": row["shortcode"], "display_name": row["display_name"] or "",
        "post_type": row["post_type"] or "reel", "image_count": _col(row, "image_count") or 0,
        "duration_seconds": row["duration_seconds"], "saved_at": _col(row, "created_at"),
        "analyzed_at": _col(row, "analyzed_at"), "hook_text": row["hook_text"] or "",
        "category": cat.get("content_category", ""), "local_path": _first_path(_col(row, "local_path")),
        "topic": dna.get("topic", ""), "niche": dna.get("niche", ""), "pillar": dna.get("content_pillar", ""),
        "hook_type": hook.get("type", ""), "summary": _summary(cat, dna, analysis),
        # A list, so the reading order survives meta_json's sorted keys.
        "analysis": [{"name": k, "text": v} for k, v in analysis.items()], "entities": entities, "from_brain": True,
    }
    meta.update({k: cat[k] for k in CATEGORY_FIELDS if k in cat})
    return meta


def _top_entities(src: sqlite3.Connection) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    noisy = ",".join("?" * len(NOISY_ENTITY_TYPES))
    for r in src.execute(
        "SELECT e.source_id AS reel, n.name, n.entity_type, e.weight FROM reel_edges e "
        "JOIN reel_entities n ON n.id = e.target_id WHERE e.source_type='reel' AND e.target_type='entity' "
        f"AND e.edge_type='features' AND n.entity_type NOT IN ({noisy}) "
        "ORDER BY e.source_id, e.weight DESC, n.mention_count DESC, n.name", NOISY_ENTITY_TYPES,
    ):
        items = out.setdefault(r["reel"], [])
        if len(items) < TOP_ENTITIES:
            items.append({"name": r["name"], "type": r["entity_type"], "weight": r["weight"]})
    return out


def _existing_reel(db: WMVDB, shortcode: str | None, url: str | None) -> sqlite3.Row | None:
    for key, value in (("shortcode", shortcode), ("url", url)):
        if value:
            rows = db.find_nodes_by_meta("reel", key, value)
            if rows:
                return rows[0]
    return None


def _upsert_reel(db: WMVDB, row: sqlite3.Row, meta: dict, label: str) -> int:
    title = f"{row['display_name'] or row['shortcode']} ({row['shortcode']})"
    existing = _existing_reel(db, row["shortcode"], row["url"])
    if existing is not None and existing["norm_title"] != normalize_title(title):
        if db.find_node("reel", title) is None:  # renamed upstream: follow the new display name
            db.conn.execute("UPDATE nodes SET title=?, norm_title=? WHERE id=?",
                            (title.strip(), normalize_title(title), existing["id"]))
        else:
            title = existing["title"]
    body = row["hook_text"] or meta.get("hook_description", "")
    return db.upsert_node("reel", title, body=body, status="active", source_file=label,
                          source_anchor=f"reels.id={row['id']}", meta=meta, commit=False)


def _import_entities(db: WMVDB, src: sqlite3.Connection, label: str
                     ) -> tuple[dict[int, int], dict[int, tuple[str, str]]]:
    """(entity id → group node id, entity id → reel tag). Dropped entities are in neither."""
    marks = ",".join("?" * len(ENTITY_TYPE_MAP))
    nodes: dict[int, int] = {}
    tags: dict[int, tuple[str, str]] = {}
    for e in src.execute(f"SELECT * FROM reel_entities WHERE entity_type IN ({marks})", list(ENTITY_TYPE_MAP)):
        node_type = ENTITY_TYPE_MAP[e["entity_type"]]
        spot = taxonomy.place(node_type, e["name"], e["entity_type"])
        if spot.group:
            nodes[e["id"]] = upsert_group(db, node_type, spot.group, alias=e["name"], source_file=label)
        elif spot.tag:
            tags[e["id"]] = spot.tag
        elif spot.unsorted:  # no rule fits: its own node, status new, for review on the clean-up page
            nodes[e["id"]] = db.upsert_node(
                node_type, e["name"], status="new", source_file=label, source_anchor=f"reel_entities.id={e['id']}",
                meta={"entity_type": e["entity_type"], "mentions": e["mention_count"], "from_reels": True,
                      "unsorted": True}, commit=False)
    return nodes, tags


def import_reels(db: WMVDB, source_db: Path | None = None) -> dict:
    path = Path(source_db or config.REELS_SOURCE_DB).expanduser()
    empty = {"reels": 0, "entities": 0, "edges": 0, "pending": 0}
    if not path.exists():
        return {"skipped": f"source DB not found: {path}", **empty}
    src = open_readonly(path)
    try:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"reels", "reel_entities", "reel_edges"} <= tables:
            return {"skipped": "source DB has no reels tables", **empty}
        reels.ensure_schema(db)
        label = f"brain:{path.name}"
        top = _top_entities(src)
        reel_ids: dict[int, int] = {}
        pending = 0
        for r in src.execute("SELECT * FROM reels ORDER BY id"):
            if r["status"] != "extracted":
                if r["url"] and reels.add_pending(db, r["url"], source="kronus",
                                                  note="Saved in Kronus but never analysed", commit=False):
                    pending += 1
                continue
            reel_ids[r["id"]] = _upsert_reel(db, r, reel_meta(r, top.get(r["id"], [])), label)
        entity_ids, entity_tags = _import_entities(db, src, label)
        links: dict[tuple[int, int], float] = {}
        tags: dict[tuple[int, str], list[str]] = {}
        for edge in src.execute(
            "SELECT source_id, target_id, weight FROM reel_edges WHERE source_type='reel' AND target_type='entity' "
            "AND edge_type='features'"
        ):
            reel = reel_ids.get(edge["source_id"])
            if not reel:
                continue
            if (node := entity_ids.get(edge["target_id"])) is not None:  # several entities can share one group
                links[(reel, node)] = max(links.get((reel, node), 0.0), edge["weight"])
            elif (tag := entity_tags.get(edge["target_id"])) is not None:
                tags.setdefault((reel, tag[0]), []).append(tag[1])
        for (reel, node), weight in links.items():
            db.upsert_edge(reel, node, "exemplifies", weight=weight, evidence="reels-kg features", commit=False)
        for (reel, key), values in tags.items():
            add_reel_tags(db, reel, key, values)
        db.conn.commit()
        return {"reels": len(reel_ids), "entities": len(set(entity_ids.values())), "edges": len(links),
                "pending": pending}
    finally:
        src.close()
