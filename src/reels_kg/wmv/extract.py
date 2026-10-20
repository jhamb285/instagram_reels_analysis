"""Gemini prose-extraction pass: founder storylines, research threads, creator references.

The model must return strict JSON `{nodes: [...], edges: [{src, dst, type, evidence, confidence}]}`.
Edges under the confidence cutoff (0.6) go to the review queue instead of the graph.
Nodes dedup by normalized title, then through a pluggable `Deduper` (embedding cosine later).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from . import config
from .db import EDGE_TYPES, NODE_TYPES, WMVDB, normalize_title

EXTRACTABLE_NODE_TYPES = ("pillar", "angle", "persona", "emotion", "enemy", "hook", "format",
                          "story_thread", "creator_ref", "structure", "idea")
MAX_CHARS_PER_CHUNK = 24_000

EXTRACT_SYSTEM = (
    "You extract a knowledge graph from marketing notes for WMV (Where's My Vibe), an event-discovery "
    "website. Output ONLY one JSON object, no prose, no markdown fences."
)

EXTRACT_PROMPT = """Extract the ideas in this document as graph nodes and edges.

Rules:
- Node types: {node_types}.
- Edge types: {edge_types}.
- Reuse existing node titles exactly when the document refers to them. Known titles:
{known_titles}
- Every edge needs `evidence`: a short verbatim span (max 25 words) from the document.
- `confidence` is 0..1: how directly the document states the relationship (1 = stated outright).
- Do not invent numbers, venues or claims that are not in the text.

Return exactly:
{{"nodes": [{{"type": "...", "title": "...", "body": "one or two sentences"}}],
  "edges": [{{"src": "title", "dst": "title", "type": "...", "evidence": "...", "confidence": 0.0}}]}}

SOURCE FILE: {source}
DOCUMENT:
{document}
"""


class ExtractionError(ValueError):
    """The model returned something that is not the strict JSON contract."""


class TextClient(Protocol):
    def analyze_text(self, prompt: str, system: str | None = None, max_tokens: int = 2048,
                     disable_thinking: bool = False) -> str: ...


class Deduper(Protocol):
    """Pluggable near-duplicate finder (e.g. Gemini text-embedding cosine > 0.92)."""

    def find_duplicate(self, db: WMVDB, node_type: str, title: str, body: str) -> int | None: ...


class NullDeduper:
    """Default: only exact normalized-title matches dedup (handled before the deduper runs)."""

    def find_duplicate(self, db: WMVDB, node_type: str, title: str, body: str) -> int | None:
        return None


@dataclass
class ExtractStats:
    nodes_created: int = 0
    nodes_merged: int = 0
    edges_added: int = 0
    edges_queued: int = 0
    dropped: list[str] = field(default_factory=list)
    cost_usd: float = 0.0


def parse_extraction(raw: str) -> dict:
    """Parse the model output. Tolerates a ```json fence; anything else must be one JSON object."""
    text = (raw or "").strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    if fence:
        text = fence.group(1)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ExtractionError(f"model output is not valid JSON: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("nodes", []), list) \
            or not isinstance(data.get("edges", []), list):
        raise ExtractionError("model output must be an object with list fields 'nodes' and 'edges'")
    return {"nodes": data.get("nodes", []), "edges": data.get("edges", [])}


def estimate_cost_usd(prompt_chars: int, output_chars: int) -> float:
    return (prompt_chars / 4 / 1e6) * config.GEMINI_USD_PER_M_INPUT + \
           (output_chars / 4 / 1e6) * config.GEMINI_USD_PER_M_OUTPUT


def chunk_text(text: str, limit: int = MAX_CHARS_PER_CHUNK) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for para in re.split(r"\n(?=#{1,3} )", text):
        if current and len(current) + len(para) > limit:
            chunks.append(current)
            current = ""
        current += ("\n" if current else "") + para
        while len(current) > limit:
            chunks.append(current[:limit])
            current = current[limit:]
    if current:
        chunks.append(current)
    return chunks


def build_prompt(db: WMVDB, document: str, source: str, max_known: int = 150) -> str:
    rows = db.conn.execute(
        "SELECT type, title FROM nodes WHERE type IN ('pillar','angle','persona','enemy','emotion') "
        "AND status NOT IN ('killed','rejected') ORDER BY type, title LIMIT ?", (max_known,)
    ).fetchall()
    known = "\n".join(f"  - [{r['type']}] {r['title']}" for r in rows) or "  (none yet)"
    return EXTRACT_PROMPT.format(node_types=", ".join(EXTRACTABLE_NODE_TYPES), edge_types=", ".join(EDGE_TYPES),
                                 known_titles=known, source=source, document=document)


def _resolve(db: WMVDB, title: str, local: dict[str, int]) -> int | None:
    key = normalize_title(title)
    if key in local:
        return local[key]
    rows = db.find_nodes_by_title(title)
    return int(rows[0]["id"]) if len(rows) >= 1 else None


def store_extraction(db: WMVDB, data: dict, source_file: str, deduper: Deduper | None = None,
                     threshold: float | None = None) -> ExtractStats:
    deduper = deduper or NullDeduper()
    threshold = config.EXTRACT_REVIEW_THRESHOLD if threshold is None else threshold
    stats = ExtractStats()
    local: dict[str, int] = {}
    for node in data.get("nodes", []):
        node_type, title = str(node.get("type", "")).strip(), str(node.get("title", "")).strip()
        if node_type not in NODE_TYPES or node_type not in EXTRACTABLE_NODE_TYPES or not normalize_title(title):
            stats.dropped.append(f"node {node_type}:{title!r}")
            continue
        body = str(node.get("body", ""))
        existing = db.find_node(node_type, title)
        dup_id = existing["id"] if existing else deduper.find_duplicate(db, node_type, title, body)
        if dup_id:
            local[normalize_title(title)] = int(dup_id)
            stats.nodes_merged += 1
            continue
        local[normalize_title(title)] = db.upsert_node(
            node_type, title, body=body, status="new", source_file=source_file, source_anchor="llm-extract",
            meta={"extracted": True}, commit=False)
        stats.nodes_created += 1

    for edge in data.get("edges", []):
        edge_type = str(edge.get("type", ""))
        src_t, dst_t = str(edge.get("src", "")), str(edge.get("dst", ""))
        try:
            confidence = min(max(float(edge.get("confidence", 0)), 0.0), 1.0)
        except (TypeError, ValueError):
            confidence = 0.0
        evidence = str(edge.get("evidence", ""))[:500]
        if edge_type not in EDGE_TYPES or not src_t or not dst_t:
            stats.dropped.append(f"edge {src_t!r} -{edge_type}-> {dst_t!r}")
            continue
        src_id, dst_id = _resolve(db, src_t, local), _resolve(db, dst_t, local)
        if confidence < threshold or src_id is None or dst_id is None:
            db.queue_for_review(src_t, dst_t, edge_type, confidence, evidence, source_file, commit=False)
            stats.edges_queued += 1
            continue
        db.upsert_edge(src_id, dst_id, edge_type, weight=confidence, evidence=evidence, commit=False)
        stats.edges_added += 1
    db.conn.commit()
    return stats


def extract_document(db: WMVDB, client: TextClient, path: Path, source_label: str,
                     deduper: Deduper | None = None) -> ExtractStats:
    total = ExtractStats()
    for i, chunk in enumerate(chunk_text(path.read_text(encoding="utf-8"))):
        prompt = build_prompt(db, chunk, source_label)
        projected = estimate_cost_usd(len(prompt) + len(EXTRACT_SYSTEM), 8192 * 4)
        if db.spent_today_usd() + projected > config.WMV_DAILY_USD_CAP:
            raise RuntimeError(f"WMV_DAILY_USD_CAP ${config.WMV_DAILY_USD_CAP:.2f} would be exceeded; "
                               f"spent today ${db.spent_today_usd():.4f}. Raise the cap or wait until tomorrow.")
        raw = client.analyze_text(prompt, system=EXTRACT_SYSTEM, max_tokens=8192, disable_thinking=True)
        cost = estimate_cost_usd(len(prompt), len(raw or ""))
        try:
            stats = store_extraction(db, parse_extraction(raw), source_label, deduper)
        except ExtractionError as e:
            db.record_job("extract", {"source": source_label, "chunk": i}, "failed", cost, error=str(e))
            total.dropped.append(f"{source_label}#chunk{i}: {e}")
            total.cost_usd += cost
            continue
        db.record_job("extract", {"source": source_label, "chunk": i}, "done", cost,
                      result={"created": stats.nodes_created, "edges": stats.edges_added, "queued": stats.edges_queued})
        for name in ("nodes_created", "nodes_merged", "edges_added", "edges_queued"):
            setattr(total, name, getattr(total, name) + getattr(stats, name))
        total.dropped += stats.dropped
        total.cost_usd += cost
    return total


def default_prose_sources(marketing_root: Path | None = None) -> list[Path]:
    """Prose the deterministic parsers can't structure: founder scripts, research threads, tone refs."""
    root = Path(marketing_root or config.MARKETING_ROOT)
    paths = sorted((root / "content/founder-episodes").glob("*.md"))
    paths = [p for p in paths if p.name != "README.md"]
    research = root / "raw_content/assets_Marketing/Research_AJ"
    paths += sorted(research.glob("[0-9][0-9]_*/0[12]_*.md"))
    paths += sorted((root / "raw_content/assets_Marketing/Content_Marketing_V2").glob("REF_02*.md"))
    return [p for p in paths if "NOTEBOOKLM" not in p.name.upper()]


def make_client() -> TextClient:
    from ..api_client import GoogleAIClient
    return GoogleAIClient(model=config.WMV_GEMINI_MODEL)
