from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from . import config
from .models import ExtractedEntity, KnowledgeGraphOutput, ReelStatus

REELS_SCHEMA_VERSION = "3"

_MIGRATION_SQL = """
CREATE TABLE IF NOT EXISTS reels (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    url              TEXT NOT NULL UNIQUE,
    shortcode        TEXT NOT NULL UNIQUE,
    display_name     TEXT,
    local_path       TEXT,
    duration_seconds REAL,
    categorization   TEXT NOT NULL DEFAULT '{}',
    analysis_json    TEXT NOT NULL DEFAULT '{}',
    content_hash     TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK(status IN ('pending','downloaded','analyzed','extracted','failed')),
    error_message    TEXT,
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    analyzed_at      TEXT,
    indexed_at       TEXT
);

CREATE INDEX IF NOT EXISTS idx_reels_shortcode ON reels(shortcode);
CREATE INDEX IF NOT EXISTS idx_reels_status ON reels(status);

CREATE TABLE IF NOT EXISTS reel_entities (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    entity_type   TEXT NOT NULL,
    properties    TEXT NOT NULL DEFAULT '{}',
    mention_count INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(name, entity_type)
);

CREATE INDEX IF NOT EXISTS idx_reel_entities_type ON reel_entities(entity_type);

CREATE TABLE IF NOT EXISTS reel_edges (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL CHECK(source_type IN ('reel','entity','brain_node')),
    source_id   INTEGER NOT NULL,
    target_type TEXT NOT NULL CHECK(target_type IN ('reel','entity','brain_node')),
    target_id   INTEGER NOT NULL,
    edge_type   TEXT NOT NULL,
    weight      REAL NOT NULL DEFAULT 1.0,
    context     TEXT,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(source_type, source_id, target_type, target_id, edge_type)
);

CREATE INDEX IF NOT EXISTS idx_reel_edges_source ON reel_edges(source_type, source_id);
CREATE INDEX IF NOT EXISTS idx_reel_edges_target ON reel_edges(target_type, target_id);
CREATE INDEX IF NOT EXISTS idx_reel_edges_type ON reel_edges(edge_type);

CREATE VIRTUAL TABLE IF NOT EXISTS reel_entities_fts USING fts5(
    name,
    properties,
    content='reel_entities',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS reel_entities_fts_insert AFTER INSERT ON reel_entities BEGIN
    INSERT INTO reel_entities_fts(rowid, name, properties)
    VALUES (new.id, new.name, new.properties);
END;

CREATE TRIGGER IF NOT EXISTS reel_entities_fts_update AFTER UPDATE ON reel_entities BEGIN
    INSERT INTO reel_entities_fts(reel_entities_fts, rowid, name, properties)
    VALUES ('delete', old.id, old.name, old.properties);
    INSERT INTO reel_entities_fts(rowid, name, properties)
    VALUES (new.id, new.name, new.properties);
END;

CREATE TRIGGER IF NOT EXISTS reel_entities_fts_delete AFTER DELETE ON reel_entities BEGIN
    INSERT INTO reel_entities_fts(reel_entities_fts, rowid, name, properties)
    VALUES ('delete', old.id, old.name, old.properties);
END;
"""


class ReelsDB:
    def __init__(self, db_path: Path | str | None = None):
        self.db_path = Path(db_path or config.DB_PATH).expanduser()
        self._conn: sqlite3.Connection | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(str(self.db_path), timeout=10)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA foreign_keys=ON")
        return self._conn

    def close(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    def migrate(self) -> None:
        cur = self.conn.execute(
            "SELECT value FROM metadata WHERE key='reels_schema_version'"
        )
        row = cur.fetchone()
        current = row[0] if row else "0"

        if current >= REELS_SCHEMA_VERSION:
            return

        if current < "1":
            self.conn.executescript(_MIGRATION_SQL)

        if current < "2":
            cols = [r[1] for r in self.conn.execute("PRAGMA table_info(reels)").fetchall()]
            if "hook_text" not in cols:
                self.conn.execute("ALTER TABLE reels ADD COLUMN hook_text TEXT")
            self._backfill_hook_text()

        if current < "3":
            cols = [r[1] for r in self.conn.execute("PRAGMA table_info(reels)").fetchall()]
            if "post_type" not in cols:
                self.conn.execute("ALTER TABLE reels ADD COLUMN post_type TEXT NOT NULL DEFAULT 'reel'")
            if "image_count" not in cols:
                self.conn.execute("ALTER TABLE reels ADD COLUMN image_count INTEGER NOT NULL DEFAULT 0")

        self.conn.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES('reels_schema_version', ?)",
            (REELS_SCHEMA_VERSION,),
        )
        self.conn.commit()

    def _backfill_hook_text(self) -> None:
        import re as _re
        rows = self.conn.execute(
            "SELECT id, analysis_json FROM reels WHERE hook_text IS NULL AND analysis_json != '{}'"
        ).fetchall()
        for row in rows:
            try:
                analysis = json.loads(row["analysis_json"])
                dna_text = analysis.get("sections", {}).get("content_dna", {}).get("text", "")
                m = _re.search(r"\{.*\}", dna_text, _re.DOTALL)
                if m:
                    dna = json.loads(m.group())
                    hook_text = dna.get("hook", {}).get("text", "")
                    if hook_text:
                        self.conn.execute("UPDATE reels SET hook_text=? WHERE id=?", (hook_text, row["id"]))
            except (json.JSONDecodeError, Exception):
                pass
        self.conn.commit()

    # ── Reel CRUD ──

    def ingest_url(self, url: str, shortcode: str) -> int | None:
        try:
            cur = self.conn.execute(
                "INSERT INTO reels(url, shortcode) VALUES(?, ?)",
                (url, shortcode),
            )
            self.conn.commit()
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None

    def get_reels_by_status(self, status: ReelStatus) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM reels WHERE status=?", (status.value,)
        ).fetchall()

    def get_reel_by_shortcode(self, shortcode: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM reels WHERE shortcode=?", (shortcode,)
        ).fetchone()

    def update_reel(self, reel_id: int, **fields: object) -> None:
        from datetime import datetime, timezone
        for k, v in fields.items():
            if k.endswith("_at") and v == "now":
                fields[k] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        sets = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [reel_id]
        self.conn.execute(f"UPDATE reels SET {sets} WHERE id=?", vals)
        self.conn.commit()

    def mark_failed(self, reel_id: int, error: str) -> None:
        self.update_reel(reel_id, status=ReelStatus.FAILED.value, error_message=error)

    # ── Entity / Edge CRUD ──

    def upsert_entity(self, entity: ExtractedEntity) -> int:
        name = entity.name.lower().strip()
        props = json.dumps(entity.properties, ensure_ascii=False)

        cur = self.conn.execute(
            "SELECT id FROM reel_entities WHERE name=? AND entity_type=?",
            (name, entity.entity_type),
        )
        row = cur.fetchone()
        if row:
            self.conn.execute(
                "UPDATE reel_entities SET mention_count = mention_count + 1, properties=? WHERE id=?",
                (props, row["id"]),
            )
            self.conn.commit()
            return row["id"]

        cur = self.conn.execute(
            "INSERT INTO reel_entities(name, entity_type, properties) VALUES(?, ?, ?)",
            (name, entity.entity_type, props),
        )
        self.conn.commit()
        return cur.lastrowid  # type: ignore[return-value]

    def insert_edge(
        self,
        source_type: str,
        source_id: int,
        target_type: str,
        target_id: int,
        edge_type: str,
        weight: float = 1.0,
        context: str | None = None,
    ) -> int | None:
        try:
            cur = self.conn.execute(
                """INSERT INTO reel_edges(source_type, source_id, target_type, target_id, edge_type, weight, context)
                   VALUES(?, ?, ?, ?, ?, ?, ?)""",
                (source_type, source_id, target_type, target_id, edge_type, weight, context),
            )
            self.conn.commit()
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None

    def store_graph(self, reel_id: int, kg: KnowledgeGraphOutput) -> None:
        entity_id_map: dict[str, int] = {}

        for entity in kg.entities:
            eid = self.upsert_entity(entity)
            entity_id_map[entity.name.lower().strip()] = eid
            self.insert_edge("reel", reel_id, "entity", eid, "features", weight=entity.confidence)

        for rel in kg.relationships:
            src_key = rel.source_entity.lower().strip()
            tgt_key = rel.target_entity.lower().strip()
            src_id = entity_id_map.get(src_key)
            tgt_id = entity_id_map.get(tgt_key)
            if src_id and tgt_id:
                self.insert_edge("entity", src_id, "entity", tgt_id, rel.edge_type, context=rel.context)

        self.update_reel(
            reel_id,
            status=ReelStatus.EXTRACTED.value,
            indexed_at="now",
        )

    def get_all_entities(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM reel_entities ORDER BY mention_count DESC").fetchall()

    def search_entities(self, query: str, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT re.*, fts.rank FROM reel_entities_fts fts "
            "JOIN reel_entities re ON re.id = fts.rowid "
            "WHERE reel_entities_fts MATCH ? ORDER BY fts.rank LIMIT ?",
            (query, limit),
        ).fetchall()

    def get_entity_edges(self, entity_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM reel_edges WHERE (source_type='entity' AND source_id=?) "
            "OR (target_type='entity' AND target_id=?)",
            (entity_id, entity_id),
        ).fetchall()

    def get_reel_entities(self, reel_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT re.* FROM reel_entities re "
            "JOIN reel_edges e ON e.target_type='entity' AND e.target_id=re.id "
            "WHERE e.source_type='reel' AND e.source_id=?",
            (reel_id,),
        ).fetchall()

    def stats(self) -> dict[str, int]:
        reels = self.conn.execute("SELECT COUNT(*) FROM reels").fetchone()[0]
        entities = self.conn.execute("SELECT COUNT(*) FROM reel_entities").fetchone()[0]
        edges = self.conn.execute("SELECT COUNT(*) FROM reel_edges").fetchone()[0]
        return {"reels": reels, "entities": entities, "edges": edges}
