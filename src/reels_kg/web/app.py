from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from ..wmv.content_routes import router as wmv_content_router
from ..wmv.publish_routes import router as wmv_publish_router
from ..wmv.reels_routes import router as wmv_reels_router
from ..wmv.routes import router as wmv_router
from .analytics import compute_analytics

DB_PATH = Path(os.environ.get("REELS_DB_PATH", "~/.kronus/brain.sqlite")).expanduser()

app = FastAPI(title="Reels Knowledge Graph", version="0.1.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(wmv_router)
app.include_router(wmv_content_router)
app.include_router(wmv_reels_router)
app.include_router(wmv_publish_router)


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC_DIR / "index.html").read_text()


@app.get("/analytics", response_class=HTMLResponse)
def analytics_page():
    return (STATIC_DIR / "analytics.html").read_text()


@app.get("/api/analytics")
def api_analytics():
    db = get_db()
    try:
        return compute_analytics(db)
    finally:
        db.close()


@app.get("/api/stats")
def stats():
    db = get_db()
    reels = db.execute("SELECT COUNT(*) as c FROM reels").fetchone()["c"]
    entities = db.execute("SELECT COUNT(*) as c FROM reel_entities").fetchone()["c"]
    edges = db.execute("SELECT COUNT(*) as c FROM reel_edges").fetchone()["c"]

    status_counts = {}
    for row in db.execute("SELECT status, COUNT(*) as c FROM reels GROUP BY status").fetchall():
        status_counts[row["status"]] = row["c"]

    entity_type_counts = {}
    for row in db.execute("SELECT entity_type, COUNT(*) as c FROM reel_entities GROUP BY entity_type ORDER BY c DESC").fetchall():
        entity_type_counts[row["entity_type"]] = row["c"]

    db.close()
    return {
        "reels": reels,
        "entities": entities,
        "edges": edges,
        "status_counts": status_counts,
        "entity_type_counts": entity_type_counts,
    }


@app.get("/api/reels")
def list_reels():
    db = get_db()
    rows = db.execute(
        "SELECT id, url, shortcode, display_name, hook_text, duration_seconds, status, created_at, analyzed_at FROM reels ORDER BY created_at DESC"
    ).fetchall()
    db.close()
    return [dict(r) for r in rows]


@app.get("/api/reels/{reel_id}")
def get_reel(reel_id: int):
    db = get_db()
    reel = db.execute("SELECT * FROM reels WHERE id=?", (reel_id,)).fetchone()
    if not reel:
        raise HTTPException(404, "Reel not found")

    reel_dict = dict(reel)
    reel_dict["categorization"] = json.loads(reel_dict.get("categorization") or "{}")

    analysis = json.loads(reel_dict.get("analysis_json") or "{}")
    sections = {}
    for key, section in analysis.get("sections", {}).items():
        sections[key] = section.get("text", "")
    reel_dict["sections"] = sections
    del reel_dict["analysis_json"]

    entities = db.execute(
        "SELECT re.* FROM reel_entities re "
        "JOIN reel_edges e ON e.target_type='entity' AND e.target_id=re.id "
        "WHERE e.source_type='reel' AND e.source_id=?",
        (reel_id,),
    ).fetchall()
    reel_dict["entities"] = [dict(e) for e in entities]

    db.close()
    return reel_dict


@app.get("/api/reels/{reel_id}/content-dna")
def get_content_dna(reel_id: int):
    db = get_db()
    reel = db.execute("SELECT analysis_json FROM reels WHERE id=?", (reel_id,)).fetchone()
    if not reel:
        raise HTTPException(404, "Reel not found")

    analysis = json.loads(reel["analysis_json"] or "{}")
    content_dna_text = analysis.get("sections", {}).get("content_dna", {}).get("text", "")

    import re
    m = re.search(r"\{.*\}", content_dna_text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group())
        except json.JSONDecodeError:
            pass

    db.close()
    return {"raw": content_dna_text}


@app.get("/api/entities")
def list_entities(
    entity_type: str | None = Query(None),
    limit: int = Query(50),
    search: str | None = Query(None),
):
    db = get_db()
    if search:
        rows = db.execute(
            "SELECT re.*, fts.rank FROM reel_entities_fts fts "
            "JOIN reel_entities re ON re.id = fts.rowid "
            "WHERE reel_entities_fts MATCH ? ORDER BY fts.rank LIMIT ?",
            (search, limit),
        ).fetchall()
    elif entity_type:
        rows = db.execute(
            "SELECT * FROM reel_entities WHERE entity_type=? ORDER BY mention_count DESC LIMIT ?",
            (entity_type, limit),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM reel_entities ORDER BY mention_count DESC LIMIT ?", (limit,)
        ).fetchall()
    db.close()
    return [dict(r) for r in rows]


@app.get("/api/entities/{entity_id}")
def get_entity(entity_id: int):
    db = get_db()
    entity = db.execute("SELECT * FROM reel_entities WHERE id=?", (entity_id,)).fetchone()
    if not entity:
        raise HTTPException(404, "Entity not found")

    edges = db.execute(
        "SELECT * FROM reel_edges WHERE (source_type='entity' AND source_id=?) "
        "OR (target_type='entity' AND target_id=?)",
        (entity_id, entity_id),
    ).fetchall()

    connected_reels = db.execute(
        "SELECT r.id, r.shortcode, r.display_name FROM reels r "
        "JOIN reel_edges e ON e.source_type='reel' AND e.source_id=r.id "
        "WHERE e.target_type='entity' AND e.target_id=?",
        (entity_id,),
    ).fetchall()

    db.close()
    return {
        **dict(entity),
        "edges": [dict(e) for e in edges],
        "reels": [dict(r) for r in connected_reels],
    }


@app.get("/api/graph")
def get_graph():
    db = get_db()
    entities = db.execute(
        "SELECT id, name, entity_type, mention_count FROM reel_entities ORDER BY mention_count DESC LIMIT 100"
    ).fetchall()
    reels = db.execute(
        "SELECT id, shortcode, display_name FROM reels WHERE status='extracted'"
    ).fetchall()
    edges = db.execute(
        "SELECT source_type, source_id, target_type, target_id, edge_type, weight FROM reel_edges LIMIT 500"
    ).fetchall()

    nodes = []
    for r in reels:
        nodes.append({"id": f"reel:{r['id']}", "label": r["display_name"] or r["shortcode"], "type": "reel"})
    for e in entities:
        nodes.append({"id": f"entity:{e['id']}", "label": e["name"], "type": e["entity_type"], "mentions": e["mention_count"]})

    links = []
    for e in edges:
        links.append({
            "source": f"{e['source_type']}:{e['source_id']}",
            "target": f"{e['target_type']}:{e['target_id']}",
            "edge_type": e["edge_type"],
            "weight": e["weight"],
        })

    db.close()
    return {"nodes": nodes, "links": links}


@app.get("/api/memory-graph")
def get_memory_graph():
    """Combined memory graph across all reels: co-occurrence, clusters, patterns."""
    db = get_db()

    total_reels = db.execute("SELECT COUNT(*) as c FROM reels WHERE status='extracted'").fetchone()["c"]

    top_entities = db.execute(
        "SELECT id, name, entity_type, mention_count FROM reel_entities ORDER BY mention_count DESC LIMIT 80"
    ).fetchall()

    type_summary = {}
    for row in db.execute("SELECT entity_type, COUNT(*) as c, SUM(mention_count) as total FROM reel_entities GROUP BY entity_type ORDER BY total DESC").fetchall():
        type_summary[row["entity_type"]] = {"count": row["c"], "total_mentions": row["total"]}

    top_entity_ids = {e["id"] for e in top_entities}
    cooccurrence: dict[str, dict] = {}
    for eid in top_entity_ids:
        reel_ids = db.execute(
            "SELECT source_id FROM reel_edges WHERE source_type='reel' AND target_type='entity' AND target_id=?",
            (eid,),
        ).fetchall()
        for r in reel_ids:
            co_entities = db.execute(
                "SELECT target_id FROM reel_edges WHERE source_type='reel' AND source_id=? AND target_type='entity' AND target_id!=?",
                (r["source_id"], eid),
            ).fetchall()
            for co in co_entities:
                if co["target_id"] in top_entity_ids:
                    pair = tuple(sorted([eid, co["target_id"]]))
                    key = f"{pair[0]}:{pair[1]}"
                    if key not in cooccurrence:
                        cooccurrence[key] = {"a": pair[0], "b": pair[1], "count": 0}
                    cooccurrence[key]["count"] += 1

    co_links = sorted(cooccurrence.values(), key=lambda x: x["count"], reverse=True)[:150]

    topic_clusters: list[dict] = []
    topics = db.execute(
        "SELECT id, name, mention_count FROM reel_entities WHERE entity_type IN ('topic', 'niche', 'content_pillar') ORDER BY mention_count DESC LIMIT 20"
    ).fetchall()
    for topic in topics:
        related = db.execute(
            "SELECT DISTINCT re.id, re.name, re.entity_type, re.mention_count FROM reel_entities re "
            "JOIN reel_edges e1 ON e1.target_type='entity' AND e1.target_id=? AND e1.source_type='reel' "
            "JOIN reel_edges e2 ON e2.source_type='reel' AND e2.source_id=e1.source_id AND e2.target_type='entity' AND e2.target_id=re.id "
            "WHERE re.id!=? ORDER BY re.mention_count DESC LIMIT 10",
            (topic["id"], topic["id"]),
        ).fetchall()
        topic_clusters.append({
            "topic": {"id": topic["id"], "name": topic["name"], "mentions": topic["mention_count"]},
            "related": [{"id": r["id"], "name": r["name"], "type": r["entity_type"], "mentions": r["mention_count"]} for r in related],
        })

    hook_patterns = []
    for row in db.execute(
        "SELECT name, mention_count, properties FROM reel_entities WHERE entity_type IN ('hook_type', 'hook_pattern') ORDER BY mention_count DESC LIMIT 10"
    ).fetchall():
        hook_patterns.append({"name": row["name"], "mentions": row["mention_count"]})

    content_formulas = []
    for row in db.execute(
        "SELECT name, mention_count FROM reel_entities WHERE entity_type='content_formula' ORDER BY mention_count DESC LIMIT 10"
    ).fetchall():
        content_formulas.append({"name": row["name"], "mentions": row["mention_count"]})

    virality = []
    for row in db.execute(
        "SELECT name, mention_count FROM reel_entities WHERE entity_type='virality_trigger' ORDER BY mention_count DESC LIMIT 10"
    ).fetchall():
        virality.append({"name": row["name"], "mentions": row["mention_count"]})

    content_gaps = []
    for row in db.execute(
        "SELECT name, mention_count FROM reel_entities WHERE entity_type='content_gap' ORDER BY mention_count DESC LIMIT 15"
    ).fetchall():
        content_gaps.append({"name": row["name"], "mentions": row["mention_count"]})

    nodes = []
    for e in top_entities:
        nodes.append({"id": e["id"], "name": e["name"], "type": e["entity_type"], "mentions": e["mention_count"]})

    db.close()
    return {
        "total_reels": total_reels,
        "type_summary": type_summary,
        "nodes": nodes,
        "co_occurrence": co_links,
        "topic_clusters": topic_clusters,
        "hook_patterns": hook_patterns,
        "content_formulas": content_formulas,
        "virality_triggers": virality,
        "content_gaps": content_gaps,
    }
