"""WMV content DB: a separate SQLite file (WMV_DB_PATH), never the Kronus brain DB.

Nodes are unique on (type, norm_title), so every ingest is an upsert and re-running it
never duplicates. Edges are unique on (src, dst, type).

Note: the plan's `references` table is named `refs` here (REFERENCES is an SQL keyword).
"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections import deque
from pathlib import Path
from typing import Any, Iterable

from . import config

SCHEMA_VERSION = 2

NODE_TYPES = (
    "pillar", "angle", "persona", "emotion", "enemy", "hook", "format", "story_thread",
    "creator_ref", "reel", "structure", "script", "style", "live_hook", "idea",
)
NODE_STATUSES = ("active", "killed", "new", "saved", "rejected", "produced")
GRAVEYARD_STATUSES = ("killed", "rejected")
REMOVED_STATUS = "rejected"  # what a node removed on the clean-up page is stored as (hidden everywhere)
EDGE_TYPES = (
    "uses_psychology", "targets_persona", "evokes_emotion", "fights_enemy", "exemplifies",
    "derived_from", "rendered_in", "similar_to", "kills", "picked", "rejected", "references",
)


def _in_list(values: Iterable[str]) -> str:
    return ",".join(f"'{v}'" for v in values)


_MIGRATIONS: dict[int, str] = {
    1: f"""
CREATE TABLE IF NOT EXISTS nodes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    type          TEXT NOT NULL CHECK(type IN ({_in_list(NODE_TYPES)})),
    title         TEXT NOT NULL,
    norm_title    TEXT NOT NULL,
    body          TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'active' CHECK(status IN ({_in_list(NODE_STATUSES)})),
    source_file   TEXT,
    source_anchor TEXT,
    meta_json     TEXT NOT NULL DEFAULT '{{}}',
    embedding     BLOB,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(type, norm_title)
);
CREATE INDEX IF NOT EXISTS idx_nodes_type ON nodes(type);
CREATE INDEX IF NOT EXISTS idx_nodes_status ON nodes(status);
CREATE INDEX IF NOT EXISTS idx_nodes_norm ON nodes(norm_title);

CREATE TABLE IF NOT EXISTS edges (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    src        INTEGER NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    dst        INTEGER NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    type       TEXT NOT NULL CHECK(type IN ({_in_list(EDGE_TYPES)})),
    weight     REAL NOT NULL DEFAULT 1.0,
    evidence   TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(src, dst, type)
);
CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst);
CREATE INDEX IF NOT EXISTS idx_edges_type ON edges(type);

CREATE TABLE IF NOT EXISTS refs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    url            TEXT NOT NULL UNIQUE,
    platform       TEXT NOT NULL DEFAULT 'instagram',
    creator        TEXT,
    views          INTEGER,
    likes          INTEGER,
    viral_flag     INTEGER NOT NULL DEFAULT 0,
    blueprint_json TEXT NOT NULL DEFAULT '{{}}',
    status         TEXT NOT NULL DEFAULT 'queued'
                   CHECK(status IN ('queued','downloaded','blueprinted','failed')),
    error_message  TEXT,
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS scripts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    reference_id INTEGER REFERENCES refs(id) ON DELETE SET NULL,
    idea_id      INTEGER REFERENCES nodes(id) ON DELETE SET NULL,
    origin       TEXT NOT NULL DEFAULT 'brief',
    draft_json   TEXT NOT NULL DEFAULT '{{}}',
    style_id     TEXT,
    status       TEXT NOT NULL DEFAULT 'drafted'
                 CHECK(status IN ('drafted','in_review','approved','exported','rejected')),
    review_notes TEXT,
    created_via  TEXT NOT NULL DEFAULT 'web',
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS script_versions (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    script_id             INTEGER NOT NULL REFERENCES scripts(id) ON DELETE CASCADE,
    version               INTEGER NOT NULL,
    draft_json            TEXT NOT NULL DEFAULT '{{}}',
    guardrail_report_json TEXT NOT NULL DEFAULT '{{}}',
    created_at            TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(script_id, version)
);

CREATE TABLE IF NOT EXISTS jobs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{{}}',
    status       TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','running','done','failed')),
    result_json  TEXT NOT NULL DEFAULT '{{}}',
    error        TEXT,
    cost_usd     REAL NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    started_at   TEXT,
    finished_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);

CREATE TABLE IF NOT EXISTS feedback (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    target_kind TEXT NOT NULL DEFAULT 'node',
    target      INTEGER NOT NULL,
    action      TEXT NOT NULL,
    reason_tag  TEXT NOT NULL DEFAULT '',
    notes       TEXT,
    source      TEXT NOT NULL DEFAULT 'web',
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(target_kind, target, action, source)
);

CREATE TABLE IF NOT EXISTS review_queue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    src_title   TEXT NOT NULL,
    src_type    TEXT,
    dst_title   TEXT NOT NULL,
    dst_type    TEXT,
    edge_type   TEXT NOT NULL,
    evidence    TEXT,
    confidence  REAL NOT NULL,
    source_file TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','accepted','rejected')),
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(src_title, dst_title, edge_type, source_file)
);

CREATE TABLE IF NOT EXISTS wmv_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
""",
    2: """
CREATE TABLE IF NOT EXISTS curation (
    type        TEXT NOT NULL,
    norm_title  TEXT NOT NULL,
    action      TEXT NOT NULL DEFAULT 'removed' CHECK(action IN ('removed')),
    prev_status TEXT NOT NULL DEFAULT 'active',
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    PRIMARY KEY (type, norm_title)
);
""",
}

_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "…": "..."})
_ARTICLES = re.compile(r"^(the|a|an)\s+")
_PUNCT = re.compile(r"[^\w\s'#@+.%-]")


def normalize_title(title: str) -> str:
    """Case/quote/whitespace-insensitive key used for dedup: `"The FOMO!"` == `fomo`."""
    text = unicodedata.normalize("NFKC", title or "").translate(_QUOTES).lower()
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("*", "").replace("`", "")
    text = _PUNCT.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" .'\"-")
    text = _ARTICLES.sub("", text)
    return text.strip()


class WMVDB:
    def __init__(self, db_path: Path | str | None = None):
        self.db_path = Path(db_path or config.WMV_DB_PATH).expanduser()
        self._conn: sqlite3.Connection | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(str(self.db_path), timeout=10, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA foreign_keys=ON")
        return self._conn

    def close(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    # ── Migrations ──

    def schema_version(self) -> int:
        self.conn.execute("CREATE TABLE IF NOT EXISTS wmv_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        row = self.conn.execute("SELECT value FROM wmv_meta WHERE key='schema_version'").fetchone()
        return int(row[0]) if row else 0

    def migrate(self) -> None:
        current = self.schema_version()
        for version in sorted(_MIGRATIONS):
            if version <= current:
                continue
            self.conn.executescript(_MIGRATIONS[version])
            self.conn.execute(
                "INSERT OR REPLACE INTO wmv_meta(key, value) VALUES('schema_version', ?)", (str(version),)
            )
        self.conn.commit()

    # ── Nodes ──

    def find_node(self, node_type: str, title: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM nodes WHERE type=? AND norm_title=?", (node_type, normalize_title(title))
        ).fetchone()

    def find_nodes_by_title(self, title: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM nodes WHERE norm_title=?", (normalize_title(title),)
        ).fetchall()

    def find_nodes_by_meta(self, node_type: str, key: str, value: Any) -> list[sqlite3.Row]:
        """Match a scalar meta value, or membership when the meta value is a list."""
        return self.conn.execute(
            "SELECT * FROM nodes WHERE type=? AND json_valid(meta_json) AND EXISTS("
            "SELECT 1 FROM json_each(nodes.meta_json, ?) WHERE json_each.value = ?)",
            (node_type, f"$.{key}", value),
        ).fetchall()

    def get_node(self, node_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()

    def upsert_node(
        self,
        node_type: str,
        title: str,
        body: str | None = None,
        status: str | None = None,
        source_file: str | None = None,
        source_anchor: str | None = None,
        meta: dict | None = None,
        commit: bool = True,
    ) -> int:
        """Insert or update a node keyed on (type, normalized title).

        `None` arguments keep the stored value; `meta` is merged key by key. A longer body
        never gets replaced by an empty one, so a sparse second source cannot erase detail.
        """
        if node_type not in NODE_TYPES:
            raise ValueError(f"Unknown node type {node_type!r}; expected one of {NODE_TYPES}")
        if status is not None and status not in NODE_STATUSES:
            raise ValueError(f"Unknown node status {status!r}; expected one of {NODE_STATUSES}")
        norm = normalize_title(title)
        if not norm:
            raise ValueError(f"Node title {title!r} is empty after normalization")

        if self.is_removed(node_type, norm):  # removed on the clean-up page: re-imports keep it hidden
            status = REMOVED_STATUS
        row = self.conn.execute(
            "SELECT id, body, meta_json FROM nodes WHERE type=? AND norm_title=?", (node_type, norm)
        ).fetchone()
        if row is None:
            cur = self.conn.execute(
                "INSERT INTO nodes(type, title, norm_title, body, status, source_file, source_anchor, meta_json) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (node_type, title.strip(), norm, body or "", status or "active", source_file,
                 source_anchor, json.dumps(meta or {}, ensure_ascii=False, sort_keys=True)),
            )
            if commit:
                self.conn.commit()
            return int(cur.lastrowid)  # type: ignore[arg-type]

        merged = json.loads(row["meta_json"] or "{}")
        merged.update(meta or {})
        sets = ["meta_json=?", "updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')"]
        vals: list[Any] = [json.dumps(merged, ensure_ascii=False, sort_keys=True)]
        if body and len(body) >= len(row["body"] or ""):
            sets.append("body=?")
            vals.append(body)
        if status is not None:
            sets.append("status=?")
            vals.append(status)
        if source_file is not None:
            sets.append("source_file=?")
            vals.append(source_file)
        if source_anchor is not None:
            sets.append("source_anchor=?")
            vals.append(source_anchor)
        vals.append(row["id"])
        self.conn.execute(f"UPDATE nodes SET {', '.join(sets)} WHERE id=?", vals)
        if commit:
            self.conn.commit()
        return int(row["id"])

    def is_removed(self, node_type: str, norm_title: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM curation WHERE type=? AND norm_title=? AND action='removed'", (node_type, norm_title)
        ).fetchone() is not None

    def set_status(self, node_id: int, status: str, commit: bool = True) -> None:
        if status not in NODE_STATUSES:
            raise ValueError(f"Unknown node status {status!r}")
        self.conn.execute(
            "UPDATE nodes SET status=?, updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?",
            (status, node_id),
        )
        if commit:
            self.conn.commit()

    # ── Edges ──

    def upsert_edge(
        self,
        src: int,
        dst: int,
        edge_type: str,
        weight: float = 1.0,
        evidence: str | None = None,
        commit: bool = True,
    ) -> int | None:
        if edge_type not in EDGE_TYPES:
            raise ValueError(f"Unknown edge type {edge_type!r}; expected one of {EDGE_TYPES}")
        if src == dst:
            return None
        self.conn.execute(
            "INSERT INTO edges(src, dst, type, weight, evidence) VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(src, dst, type) DO UPDATE SET weight=excluded.weight, "
            "evidence=COALESCE(excluded.evidence, edges.evidence)",
            (src, dst, edge_type, weight, evidence),
        )
        row = self.conn.execute(
            "SELECT id FROM edges WHERE src=? AND dst=? AND type=?", (src, dst, edge_type)
        ).fetchone()
        if commit:
            self.conn.commit()
        return int(row["id"]) if row else None

    def edges_for(self, node_ids: Iterable[int]) -> list[sqlite3.Row]:
        ids = list(node_ids)
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        return self.conn.execute(
            f"SELECT * FROM edges WHERE src IN ({marks}) OR dst IN ({marks})", ids + ids
        ).fetchall()

    # ── Feedback / review queue ──

    def add_feedback(
        self,
        target: int,
        action: str,
        reason_tag: str = "",
        notes: str | None = None,
        source: str = "web",
        target_kind: str = "node",
        commit: bool = True,
    ) -> None:
        self.conn.execute(
            "INSERT INTO feedback(target_kind, target, action, reason_tag, notes, source) "
            "VALUES(?, ?, ?, ?, ?, ?) ON CONFLICT(target_kind, target, action, source) "
            "DO UPDATE SET reason_tag=excluded.reason_tag, notes=excluded.notes",
            (target_kind, target, action, reason_tag, notes, source),
        )
        if commit:
            self.conn.commit()

    def queue_for_review(
        self,
        src_title: str,
        dst_title: str,
        edge_type: str,
        confidence: float,
        evidence: str | None = None,
        source_file: str = "",
        src_type: str | None = None,
        dst_type: str | None = None,
        commit: bool = True,
    ) -> None:
        self.conn.execute(
            "INSERT INTO review_queue(src_title, src_type, dst_title, dst_type, edge_type, evidence, "
            "confidence, source_file) VALUES(?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(src_title, dst_title, edge_type, source_file) DO UPDATE SET "
            "confidence=excluded.confidence, evidence=excluded.evidence",
            (src_title, src_type, dst_title, dst_type, edge_type, evidence, confidence, source_file),
        )
        if commit:
            self.conn.commit()

    def review_queue(self, status: str = "pending", limit: int = 200) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM review_queue WHERE status=? ORDER BY confidence DESC, id LIMIT ?",
            (status, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    # ── Jobs (cost ledger for the daily cap) ──

    def record_job(self, kind: str, payload: dict, status: str, cost_usd: float = 0.0,
                   result: dict | None = None, error: str | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO jobs(kind, payload_json, status, result_json, error, cost_usd, started_at, finished_at) "
            "VALUES(?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%SZ','now'), strftime('%Y-%m-%dT%H:%M:%SZ','now'))",
            (kind, json.dumps(payload), status, json.dumps(result or {}), error, cost_usd),
        )
        self.conn.commit()
        return int(cur.lastrowid)  # type: ignore[arg-type]

    def spent_today_usd(self) -> float:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM jobs WHERE substr(created_at, 1, 10) = strftime('%Y-%m-%d','now')"
        ).fetchone()
        return float(row[0])

    # ── Graph queries ──

    def graph(self, types: list[str] | None = None, include_killed: bool = False) -> dict:
        where, params = [], []
        if types:
            where.append(f"type IN ({','.join('?' * len(types))})")
            params.extend(types)
        if not include_killed:
            where.append(f"status NOT IN ({_in_list(GRAVEYARD_STATUSES)})")
        sql = "SELECT id, type, title, status FROM nodes"
        if where:
            sql += " WHERE " + " AND ".join(where)
        nodes = [dict(r) for r in self.conn.execute(sql + " ORDER BY id", params).fetchall()]
        ids = {n["id"] for n in nodes}
        links = [
            {"source": r["src"], "target": r["dst"], "type": r["type"], "weight": r["weight"]}
            for r in self.conn.execute("SELECT src, dst, type, weight FROM edges ORDER BY id").fetchall()
            if r["src"] in ids and r["dst"] in ids
        ]
        degree: dict[int, int] = {}
        for link in links:
            degree[link["source"]] = degree.get(link["source"], 0) + 1
            degree[link["target"]] = degree.get(link["target"], 0) + 1
        for node in nodes:
            node["degree"] = degree.get(node["id"], 0)
        return {"nodes": nodes, "links": links}

    def neighbourhood(self, node_id: int, hops: int = 2, limit: int = 250) -> dict | None:
        root = self.get_node(node_id)
        if root is None:
            return None
        seen: dict[int, int] = {node_id: 0}
        frontier = deque([node_id])
        while frontier:
            current = frontier.popleft()
            if seen[current] >= hops:
                continue
            for edge in self.edges_for([current]):
                other = edge["dst"] if edge["src"] == current else edge["src"]
                if other not in seen and len(seen) < limit:
                    seen[other] = seen[current] + 1
                    frontier.append(other)
        marks = ",".join("?" * len(seen))
        rows = self.conn.execute(
            f"SELECT id, type, title, status FROM nodes WHERE id IN ({marks})", list(seen)
        ).fetchall()
        neighbours = sorted(
            ({**dict(r), "hop": seen[r["id"]]} for r in rows if r["id"] != node_id),
            key=lambda n: (n["hop"], n["type"], n["title"]),
        )
        edges = [
            {"id": e["id"], "source": e["src"], "target": e["dst"], "type": e["type"],
             "weight": e["weight"], "evidence": e["evidence"]}
            for e in self.edges_for(seen)
            if e["src"] in seen and e["dst"] in seen
        ]
        node = dict(root)
        node.pop("embedding", None)
        node["meta"] = json.loads(node.pop("meta_json") or "{}")
        return {"node": node, "neighbours": neighbours, "edges": edges}

    def stats(self) -> dict:
        def grouped(sql: str) -> dict[str, int]:
            return {r[0]: r[1] for r in self.conn.execute(sql).fetchall()}

        return {
            "nodes": self.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0],
            "edges": self.conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0],
            "nodes_by_type": grouped("SELECT type, COUNT(*) FROM nodes GROUP BY type ORDER BY type"),
            "nodes_by_status": grouped("SELECT status, COUNT(*) FROM nodes GROUP BY status ORDER BY status"),
            "edges_by_type": grouped("SELECT type, COUNT(*) FROM edges GROUP BY type ORDER BY type"),
            "feedback": self.conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0],
            "review_queue_pending": self.conn.execute(
                "SELECT COUNT(*) FROM review_queue WHERE status='pending'"
            ).fetchone()[0],
        }
