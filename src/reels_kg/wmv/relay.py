"""Mac relay: the server's AI calls answered by headless Claude on Arpit's Mac (WMV_AI_PROVIDER=mac_claude).

The free Gemini key allows 20 calls a day, so "Copy" (blueprint + script + style pick) runs out fast. Instead the
server writes each call to `ai_requests` and waits; the Mac agent (`reels-kg wmv agent`, mac_agent.py) claims it
over the bearer-token API, fetches the media, answers with `claude -p` on the subscription and posts the text back.

`RelayClient` has the same interface as GeminiClient, so blueprint.py, writer.py and styles.py don't change.
Only the background job worker calls it, so blocking while the Mac works is fine.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import config
from .db import WMVDB
from .gemini import GeminiResult, MediaPart, Part, Usage

MODEL_LABEL = "claude (Mac)"
POLL_SECONDS = 2.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    label       TEXT NOT NULL,
    prompt      TEXT NOT NULL,
    system      TEXT,
    schema_json TEXT,
    media_json  TEXT NOT NULL DEFAULT '[]',
    status      TEXT NOT NULL DEFAULT 'queued',
    answer      TEXT,
    error       TEXT,
    agent       TEXT,
    created_at  REAL NOT NULL,
    claimed_at  REAL,
    finished_at REAL
);
"""
_AGENT_SEEN_KEY = "relay_agent_seen"


class RelayError(RuntimeError):
    code = "mac_ai_failed"


class MacOffline(RelayError):
    code = "mac_offline"


def ensure_schema(db: WMVDB) -> None:
    db.conn.executescript(_SCHEMA)


def _media(parts: list[Part]) -> tuple[str, list[dict]]:
    texts, media = [], []
    for part in parts:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, MediaPart) and part.path is not None:
            media.append({"path": str(part.path), "mime_type": part.mime_type, "label": part.label,
                          "end_offset": part.end_offset})
    return "\n\n".join(texts), media


def submit(db: WMVDB, label: str, prompt: str, schema: dict | None, system: str | None = None,
           media: list[dict] | None = None) -> int:
    ensure_schema(db)
    cur = db.conn.execute(
        "INSERT INTO ai_requests(label, prompt, system, schema_json, media_json, created_at) VALUES(?,?,?,?,?,?)",
        (label, prompt, system, json.dumps(schema) if schema else None, json.dumps(media or []), time.time()))
    db.conn.commit()
    return int(cur.lastrowid)


def wait(db: WMVDB, request_id: int, claim_timeout: float | None = None, answer_timeout: float | None = None) -> str:
    """Block until the Mac answers. Unclaimed after claim_timeout → MacOffline; claimed but silent → RelayError."""
    claim_timeout = config.WMV_RELAY_CLAIM_TIMEOUT if claim_timeout is None else claim_timeout
    answer_timeout = config.WMV_RELAY_ANSWER_TIMEOUT if answer_timeout is None else answer_timeout
    while True:
        row = db.conn.execute("SELECT * FROM ai_requests WHERE id=?", (request_id,)).fetchone()
        now = time.time()
        if row["status"] == "done":
            return row["answer"] or ""
        if row["status"] == "failed":
            raise RelayError(f"Claude on the Mac failed: {row['error']}")
        if row["status"] == "queued" and now - row["created_at"] > claim_timeout:
            _finish(db, request_id, "failed", error="nobody claimed it")
            raise MacOffline("Your Mac didn't pick this up (is it on, with the WMV agent running?). "
                             "Press Retry copy once it is.")
        if row["status"] == "claimed" and now - (row["claimed_at"] or now) > answer_timeout:
            _finish(db, request_id, "failed", error="timed out")
            raise RelayError("Claude on the Mac took too long to answer. Press Retry copy.")
        time.sleep(POLL_SECONDS)


def _finish(db: WMVDB, request_id: int, status: str, answer: str | None = None, error: str | None = None) -> bool:
    cur = db.conn.execute(
        "UPDATE ai_requests SET status=?, answer=?, error=?, finished_at=? WHERE id=? AND status IN ('queued','claimed')",
        (status, answer, (error or "")[:2000] or None, time.time(), request_id))
    db.conn.commit()
    return cur.rowcount > 0


# ── Agent side of the API ──

def claim(db: WMVDB, agent: str) -> dict | None:
    """Oldest queued request (or one a vanished agent claimed long ago), marked claimed; media as indexes only."""
    ensure_schema(db)
    now = time.time()
    db.conn.execute("INSERT OR REPLACE INTO wmv_meta(key, value) VALUES(?, ?)", (_AGENT_SEEN_KEY, str(now)))
    row = db.conn.execute(
        "SELECT * FROM ai_requests WHERE status='queued' OR (status='claimed' AND claimed_at < ?) ORDER BY id LIMIT 1",
        (now - config.WMV_RELAY_ANSWER_TIMEOUT,)).fetchone()
    if row is None:
        db.conn.commit()
        return None
    db.conn.execute("UPDATE ai_requests SET status='claimed', claimed_at=?, agent=? WHERE id=?", (now, agent, row["id"]))
    db.conn.commit()
    media = json.loads(row["media_json"] or "[]")
    return {"id": row["id"], "label": row["label"], "prompt": row["prompt"], "system": row["system"],
            "schema": json.loads(row["schema_json"]) if row["schema_json"] else None,
            "media": [{"index": i, "mime_type": m["mime_type"], "label": m["label"], "end_offset": m.get("end_offset")}
                      for i, m in enumerate(media)]}


def media_path(db: WMVDB, request_id: int, index: int) -> Path | None:
    ensure_schema(db)
    row = db.conn.execute("SELECT media_json, status FROM ai_requests WHERE id=?", (request_id,)).fetchone()
    if row is None or row["status"] != "claimed":
        return None
    media = json.loads(row["media_json"] or "[]")
    if not 0 <= index < len(media):
        return None
    path = Path(media[index]["path"])
    return path if path.is_file() else None


def answer(db: WMVDB, request_id: int, text: str | None = None, error: str | None = None) -> bool:
    ensure_schema(db)
    return _finish(db, request_id, "failed" if error else "done", answer=text, error=error)


def agent_last_seen(db: WMVDB) -> float | None:
    row = db.conn.execute("SELECT value FROM wmv_meta WHERE key=?", (_AGENT_SEEN_KEY,)).fetchone()
    return float(row[0]) if row else None


class RelayClient:
    """GeminiLike over the Mac relay. Uses its own DB connection, so it works from any thread."""

    def __init__(self, db_path: Path | str | None = None):
        self.db_path = db_path or config.WMV_DB_PATH

    def _ask(self, label: str, prompt: str, schema: dict | None, system: str | None, media: list[dict]) -> GeminiResult:
        db = WMVDB(self.db_path)
        try:
            text = wait(db, submit(db, label, prompt, schema, system, media))
        finally:
            db.close()
        return GeminiResult(text=text, usage=Usage(model=MODEL_LABEL), used_schema=bool(schema))

    def multimodal_json(self, parts: list[Part], schema: dict | None, label: str,
                        temperature: float = 0.2, max_output_tokens: int = 16_384) -> GeminiResult:
        prompt, media = _media(parts)
        return self._ask(label, prompt, schema, None, media)

    def text_json(self, prompt: str, schema: dict | None, label: str, temperature: float = 0.7,
                  max_output_tokens: int = 8192, system: str | None = None) -> GeminiResult:
        return self._ask(label, prompt, schema, system, [])
