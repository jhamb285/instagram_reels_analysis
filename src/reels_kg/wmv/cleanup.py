"""Mind map clean-up: list one node type with what it means and what it links to, remove or restore nodes.

A removal is recorded in `curation` keyed on (type, norm_title), and the node's status becomes REMOVED_STATUS,
so the mind map, idea discovery and extraction all skip it. `WMVDB.upsert_node` checks `curation`, so a
re-import from the markdown sources or the reels DB cannot bring a removed node back. Restore undoes both.
"""
from __future__ import annotations

import json
from collections import defaultdict

from .categories import category_of_type
from .db import GRAVEYARD_STATUSES, NODE_TYPES, REMOVED_STATUS, WMVDB

# (label, what this type means in one line) — shown above the list so each item can be judged against it
TYPE_INFO: dict[str, tuple[str, str]] = {
    "pillar": ("Pillar", "A psychology principle a video leans on, e.g. FOMO, loss aversion, social proof."),
    "angle": ("Angle", "One of WMV's arguments for why the app matters (A1–A13 in MASTER_ANGLES)."),
    "persona": ("Persona", "A type of viewer a video talks to, e.g. Last-to-Know Larry."),
    "emotion": ("Emotion", "The feeling a video should leave the viewer with, e.g. relief, FOMO."),
    "enemy": ("Enemy", "What WMV is against, e.g. pay-to-play ticket platforms, the Instagram algorithm."),
    "hook": ("Hook", "An opening line: the first 1–3 seconds of a video."),
    "format": ("Format", "What the video looks like on screen: talking head, carousel, split screen, or a WMV series."),
    "structure": ("Structure", "How a reel is built, grouped into story shapes, hooks, attention beats and CTAs."),
    "story_thread": ("Story thread", "A founder-episode or series concept still being developed."),
    "creator_ref": ("Creator ref", "A brand or creator whose voice is a reference (or an example of what not to sound like)."),
    "reel": ("Reel", "A reference reel you sent to Kronus that has been analysed."),
    "script": ("Script", "A written WMV video script (produced, drafted or generated here)."),
    "style": ("Style", "A visual motion style a script can be rendered in."),
    "live_hook": ("Live hook", "A live number from the WMV app a hook can quote, e.g. venues posting today."),
    "idea": ("Idea", "A video idea generated on the Ideas page (angle × persona × emotion × format)."),
}

SAMPLE_LINKS = 4


def type_counts(db: WMVDB) -> list[dict]:
    """Every node type with its label, definition, shown and removed counts."""
    counts: dict[str, dict[str, int]] = defaultdict(lambda: {"shown": 0, "hidden": 0})
    for r in db.conn.execute("SELECT type, status, COUNT(*) n FROM nodes GROUP BY type, status"):
        counts[r["type"]]["hidden" if r["status"] in GRAVEYARD_STATUSES else "shown"] += r["n"]
    removed = dict(db.conn.execute("SELECT type, COUNT(*) FROM curation GROUP BY type").fetchall())
    return [{"type": t, "label": TYPE_INFO[t][0], "definition": TYPE_INFO[t][1], **counts[t],
             "removed": removed.get(t, 0), "category": category_of_type(t)} for t in NODE_TYPES if t in TYPE_INFO]


def list_type(db: WMVDB, node_type: str) -> dict:
    """The nodes of one type: title, body, status, whether removed here, link count and a few linked nodes."""
    if node_type not in TYPE_INFO:
        raise ValueError(f"Unknown node type {node_type!r}; expected one of {list(TYPE_INFO)}")
    rows = db.conn.execute(
        "SELECT n.id, n.title, n.body, n.status, n.source_file, n.meta_json, c.created_at AS removed_at, c.note "
        "FROM nodes n LEFT JOIN curation c ON c.type=n.type AND c.norm_title=n.norm_title "
        "WHERE n.type=? ORDER BY n.title COLLATE NOCASE", (node_type,)).fetchall()
    links = _links(db, [r["id"] for r in rows])
    items = [{"id": r["id"], "title": r["title"], "body": r["body"], "status": r["status"],
              "removed": r["removed_at"] is not None, "note": r["note"] or "", "source": r["source_file"] or "",
              "links": len(links[r["id"]]), "linked": links[r["id"]][:SAMPLE_LINKS], **_group_info(r["meta_json"])}
             for r in rows]
    label, definition = TYPE_INFO[node_type]
    return {"type": node_type, "label": label, "definition": definition, "items": items}


def _group_info(meta_json: str | None) -> dict:
    """Taxonomy groups: their kind and the names merged into them; reel entities no rule placed: unsorted."""
    meta = json.loads(meta_json or "{}")
    return {"kind": meta.get("kind_label", ""), "aliases": meta.get("aliases", []) if meta.get("group") else [],
            "unsorted": bool(meta.get("unsorted"))}


def _links(db: WMVDB, ids: list[int]) -> dict[int, list[dict]]:
    """For each id, its live neighbours (type, title, edge), most-connected first."""
    out: dict[int, list[dict]] = defaultdict(list)
    if not ids:
        return out
    wanted = set(ids)
    graveyard = ",".join("?" * len(GRAVEYARD_STATUSES))
    for e in db.conn.execute(
        "SELECT e.src, e.dst, e.type, e.weight, s.type st, s.title stitle, d.type dt, d.title dtitle "
        "FROM edges e JOIN nodes s ON s.id=e.src JOIN nodes d ON d.id=e.dst "
        f"WHERE s.status NOT IN ({graveyard}) AND d.status NOT IN ({graveyard}) ORDER BY e.weight DESC, e.id",
        list(GRAVEYARD_STATUSES) * 2,
    ):
        if e["src"] in wanted:
            out[e["src"]].append({"type": e["dt"], "title": e["dtitle"], "edge": e["type"]})
        if e["dst"] in wanted:
            out[e["dst"]].append({"type": e["st"], "title": e["stitle"], "edge": e["type"]})
    return out


def remove(db: WMVDB, ids: list[int], note: str = "") -> int:
    """Hide these nodes everywhere and keep them hidden through re-imports. Returns how many were removed."""
    removed = 0
    for row in _rows(db, ids):
        cur = db.conn.execute(
            "INSERT OR IGNORE INTO curation(type, norm_title, action, prev_status, note) VALUES(?, ?, 'removed', ?, ?)",
            (row["type"], row["norm_title"], row["status"], note[:500]))
        if cur.rowcount:
            db.set_status(row["id"], REMOVED_STATUS, commit=False)
            removed += 1
    db.conn.commit()
    return removed


def restore(db: WMVDB, ids: list[int]) -> int:
    """Undo `remove`: the node gets back the status it had. Returns how many were restored."""
    restored = 0
    for row in _rows(db, ids):
        cur = db.conn.execute(
            "DELETE FROM curation WHERE type=? AND norm_title=? RETURNING prev_status", (row["type"], row["norm_title"]))
        prev = cur.fetchone()
        if prev:
            db.set_status(row["id"], prev["prev_status"], commit=False)
            restored += 1
    db.conn.commit()
    return restored


def _rows(db: WMVDB, ids: list[int]) -> list:
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return db.conn.execute(f"SELECT id, type, norm_title, status FROM nodes WHERE id IN ({marks})", ids).fetchall()
