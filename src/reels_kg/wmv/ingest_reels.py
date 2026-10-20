"""One-time, read-only import of the analysed reels (+ their main structural entities).

Opens the Kronus brain DB with a `mode=ro` URI, so it can never write to it.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from . import config
from .db import WMVDB

# reel_entities.entity_type → WMV node type. Only structural "how the reel works" entities
# are imported; topics/tools/people stay in reels-kg.
ENTITY_TYPE_MAP = {
    "hook_type": "structure", "hook_pattern": "structure", "content_formula": "structure",
    "narrative_arc": "structure", "retention_mechanic": "structure", "virality_trigger": "structure",
    "pacing_style": "structure", "cta_type": "structure", "content_format": "format",
}


def open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def import_reels(db: WMVDB, source_db: Path | None = None) -> dict:
    path = Path(source_db or config.REELS_SOURCE_DB).expanduser()
    if not path.exists():
        return {"skipped": f"source DB not found: {path}", "reels": 0, "entities": 0, "edges": 0}
    src = open_readonly(path)
    try:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"reels", "reel_entities", "reel_edges"} <= tables:
            return {"skipped": "source DB has no reels tables", "reels": 0, "entities": 0, "edges": 0}
        label = f"brain:{path.name}"
        reel_ids: dict[int, int] = {}
        for r in src.execute("SELECT * FROM reels WHERE status='extracted' ORDER BY id"):
            cat = json.loads(r["categorization"] or "{}")
            title = r["display_name"] or r["shortcode"]
            reel_ids[r["id"]] = db.upsert_node(
                "reel", f"{title} ({r['shortcode']})", body=r["hook_text"] or cat.get("hook_description", ""),
                status="active", source_file=label, source_anchor=f"reels.id={r['id']}",
                meta={"url": r["url"], "shortcode": r["shortcode"], "post_type": r["post_type"],
                      "duration_seconds": r["duration_seconds"], "category": cat.get("content_category", ""),
                      "hook_rating": cat.get("hook_rating")},
                commit=False)
        marks = ",".join("?" * len(ENTITY_TYPE_MAP))
        entity_ids: dict[int, int] = {}
        for e in src.execute(f"SELECT * FROM reel_entities WHERE entity_type IN ({marks})", list(ENTITY_TYPE_MAP)):
            entity_ids[e["id"]] = db.upsert_node(
                ENTITY_TYPE_MAP[e["entity_type"]], e["name"], status="active", source_file=label,
                source_anchor=f"reel_entities.id={e['id']}",
                meta={"entity_type": e["entity_type"], "mentions": e["mention_count"], "from_reels": True},
                commit=False)
        edges = 0
        for edge in src.execute(
            "SELECT source_id, target_id, weight FROM reel_edges WHERE source_type='reel' AND target_type='entity' "
            "AND edge_type='features'"
        ):
            s, d = reel_ids.get(edge["source_id"]), entity_ids.get(edge["target_id"])
            if s and d:
                db.upsert_edge(s, d, "exemplifies", weight=edge["weight"], evidence="reels-kg features", commit=False)
                edges += 1
        db.conn.commit()
        return {"reels": len(reel_ids), "entities": len(entity_ids), "edges": edges}
    finally:
        src.close()
