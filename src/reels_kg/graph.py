from __future__ import annotations

import re
import sqlite3

from .db import ReelsDB

RELEVANCE_THRESHOLD = -5.0


def _sanitize_fts(name: str) -> str:
    cleaned = re.sub(r"[^\w\s]", " ", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def bridge_to_brain(db: ReelsDB) -> int:
    entities = db.get_all_entities()
    bridged = 0

    for entity in entities:
        name = entity["name"]
        safe = _sanitize_fts(name)
        if not safe:
            continue
        try:
            matches = db.conn.execute(
                "SELECT rowid, title, rank FROM nodes_fts WHERE nodes_fts MATCH ? ORDER BY rank LIMIT 3",
                (f'"{safe}"',),
            ).fetchall()
        except sqlite3.OperationalError:
            continue

        for match in matches:
            if match["rank"] > RELEVANCE_THRESHOLD:
                continue
            result = db.insert_edge(
                source_type="entity",
                source_id=entity["id"],
                target_type="brain_node",
                target_id=match["rowid"],
                edge_type="related_to",
                weight=abs(match["rank"]),
                context=f"Entity '{name}' matched brain node '{match['title']}'",
            )
            if result is not None:
                bridged += 1

    return bridged
