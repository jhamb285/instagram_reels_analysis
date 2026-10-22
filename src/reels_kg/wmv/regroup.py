"""Fold reel-derived structure/format nodes into the taxonomy groups, and hide doc work items.

`upsert_group` is what the reel importer calls for every entity; `regroup` is the one-off that moves
nodes imported before the groups existed. Nothing is deleted: a merged node keeps its own edges, gets
hidden through the clean-up `curation` table (note "merged into …"), and can be restored from /wmv/cleanup.
"""
from __future__ import annotations

import json
from collections import Counter

from . import cleanup, taxonomy
from .db import WMVDB

WORK_ITEM_NOTE = "work item from MASTER_ANGLES, not a format or idea"


def upsert_group(db: WMVDB, node_type: str, group: taxonomy.Group, alias: str | None = None,
                 source_file: str | None = None) -> int:
    """The group's node (created on first use), with `alias` added to its merged names."""
    found = db.find_node(node_type, group.title)
    if found and found["title"] != group.title:  # e.g. an imported "problem solution" node becomes the group
        db.conn.execute("UPDATE nodes SET title=? WHERE id=?", (group.title, found["id"]))
    meta = taxonomy.group_meta(group)
    aliases = set(json.loads(found["meta_json"] or "{}").get("aliases", [])) if found else set()
    if alias and alias.strip().lower() != group.title.lower():
        aliases.add(alias.strip())
    meta["aliases"] = sorted(aliases)
    return db.upsert_node(node_type, group.title, body=group.definition, status="active", source_file=source_file,
                          source_anchor=f"taxonomy:{group.kind}", meta=meta, commit=False)


def merge_into(db: WMVDB, old_id: int, target_id: int, old_title: str) -> int:
    """Copy old_id's edges onto target_id (higher weight wins, old title kept in the evidence). Returns edges copied."""
    copied = 0
    for edge in db.conn.execute("SELECT * FROM edges WHERE src=? OR dst=?", (old_id, old_id)).fetchall():
        src = target_id if edge["src"] == old_id else edge["src"]
        dst = target_id if edge["dst"] == old_id else edge["dst"]
        if src == dst:
            continue
        evidence = edge["evidence"] or ""
        evidence = evidence if old_title in evidence else f"{evidence} [{old_title}]".strip()
        existing = db.conn.execute("SELECT weight FROM edges WHERE src=? AND dst=? AND type=?",
                                   (src, dst, edge["type"])).fetchone()
        weight = max(edge["weight"], existing["weight"]) if existing else edge["weight"]
        db.upsert_edge(src, dst, edge["type"], weight=weight, evidence=evidence, commit=False)
        copied += 1
    return copied


def add_reel_tags(db: WMVDB, reel_id: int, key: str, values: list[str]) -> None:
    row = db.get_node(reel_id)
    if row is None:
        return
    meta = json.loads(row["meta_json"] or "{}")
    meta[key] = sorted(set(meta.get(key, [])) | set(values))
    db.conn.execute("UPDATE nodes SET meta_json=? WHERE id=?", (json.dumps(meta, ensure_ascii=False, sort_keys=True),
                                                                 reel_id))


def _reels_of(db: WMVDB, node_id: int) -> list[int]:
    return [r[0] for r in db.conn.execute(
        "SELECT e.src FROM edges e JOIN nodes n ON n.id=e.src WHERE e.dst=? AND n.type='reel'", (node_id,))]


def regroup(db: WMVDB) -> dict:
    """Move every ungrouped reel-derived structure/format node into its group. Idempotent."""
    before = _counts(db)
    outcome: Counter[str] = Counter()
    rows = db.conn.execute(
        "SELECT id, type, title, status, meta_json FROM nodes WHERE type IN ('structure','format') "
        "AND json_extract(meta_json,'$.from_reels')=1 AND json_extract(meta_json,'$.group') IS NULL "
        "AND status NOT IN ('killed','rejected')").fetchall()
    for row in rows:
        meta = json.loads(row["meta_json"] or "{}")
        spot = taxonomy.place(row["type"], row["title"], meta.get("entity_type"))
        if spot.unsorted:
            db.set_status(row["id"], "new", commit=False)
            outcome["unsorted"] += 1
            continue
        if spot.group:
            target = upsert_group(db, row["type"], spot.group, alias=row["title"], source_file="taxonomy")
            if target == row["id"]:  # the raw node already carries the group's name: it becomes the group
                outcome["became_group"] += 1
                continue
            outcome["edges_copied"] += merge_into(db, row["id"], target, row["title"])
            note = f"merged into {spot.group.title}"
        elif spot.tag:
            for reel in _reels_of(db, row["id"]):
                add_reel_tags(db, reel, spot.tag[0], [spot.tag[1]])
            note = f"now a {spot.tag[0].replace('_tags', '')} tag on its reels"
        else:
            note = "too generic to keep (e.g. 'mp4 video', 'no cta')"
        outcome["hidden"] += cleanup.remove(db, [row["id"]], note=note)
    work = [r["id"] for r in db.conn.execute(
        "SELECT id FROM nodes WHERE status NOT IN ('killed','rejected') AND (json_extract(meta_json,'$.keep_list')=1 "
        f"OR (type='format' AND title IN ({','.join('?' * len(taxonomy.WORK_ITEM_TITLES))})))",
        taxonomy.WORK_ITEM_TITLES)]
    outcome["work_items_hidden"] = cleanup.remove(db, work, note=WORK_ITEM_NOTE)
    db.conn.commit()
    return {"before": before, "after": _counts(db), **outcome}


def _counts(db: WMVDB) -> dict[str, int]:
    return {t: db.conn.execute(
        "SELECT COUNT(*) FROM nodes WHERE type=? AND status NOT IN ('killed','rejected')", (t,)).fetchone()[0]
        for t in ("structure", "format", "idea")}
