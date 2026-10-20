"""Data access for the reference pipeline, scripts and jobs (P2/P3).

Kept out of db.py so the parallel idea-engine branch merges cleanly. The few extra columns
these features need are added idempotently by `ensure_schema` (checked with PRAGMA
table_info), so they never collide with numbered migrations in db.py.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from .db import WMVDB

_EXTRA_COLUMNS: dict[str, dict[str, str]] = {
    "refs": {"meta_json": "TEXT NOT NULL DEFAULT '{}'"},
    "jobs": {"stage": "TEXT", "ref_id": "INTEGER", "script_id": "INTEGER"},
    "scripts": {"hook_pick": "TEXT", "city": "TEXT", "node_id": "INTEGER", "input_json": "TEXT NOT NULL DEFAULT '{}'"},
}

JOB_KINDS = ("blueprint", "profile", "script")
REVIEW_ACTIONS = ("approve", "reject", "regenerate")


def ensure_schema(db: WMVDB) -> None:
    db.migrate()
    for table, columns in _EXTRA_COLUMNS.items():
        have = {r[1] for r in db.conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, ddl in columns.items():
            if name not in have:
                db.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
    db.conn.commit()


def _now_sql() -> str:
    return "strftime('%Y-%m-%dT%H:%M:%SZ','now')"


def _loads(raw: str | None, default: Any) -> Any:
    try:
        return json.loads(raw) if raw else default
    except (TypeError, json.JSONDecodeError):
        return default


# ── refs ──

def upsert_ref(db: WMVDB, url: str, platform: str, creator: str | None = None, views: int | None = None,
               likes: int | None = None, viral_flag: bool = False, meta: dict | None = None,
               status: str | None = None) -> int:
    row = db.conn.execute("SELECT id, meta_json FROM refs WHERE url=?", (url,)).fetchone()
    if row is None:
        cur = db.conn.execute(
            "INSERT INTO refs(url, platform, creator, views, likes, viral_flag, meta_json, status) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (url, platform, creator, views, likes, int(viral_flag), json.dumps(meta or {}), status or "queued"),
        )
        db.conn.commit()
        return int(cur.lastrowid)  # type: ignore[arg-type]
    merged = _loads(row["meta_json"], {})
    merged.update(meta or {})
    db.conn.execute(
        f"UPDATE refs SET platform=?, creator=COALESCE(?, creator), views=COALESCE(?, views), "
        f"likes=COALESCE(?, likes), viral_flag=MAX(viral_flag, ?), meta_json=?, "
        f"status=COALESCE(?, status), updated_at={_now_sql()} WHERE id=?",
        (platform, creator, views, likes, int(viral_flag), json.dumps(merged), status, row["id"]),
    )
    db.conn.commit()
    return int(row["id"])


def update_ref(db: WMVDB, ref_id: int, status: str | None = None, blueprint: dict | None = None,
               meta: dict | None = None, error: str | None = None, **fields: Any) -> None:
    sets, vals = [f"updated_at={_now_sql()}"], []
    if status is not None:
        sets.append("status=?")
        vals.append(status)
    if blueprint is not None:
        sets.append("blueprint_json=?")
        vals.append(json.dumps(blueprint, ensure_ascii=False))
    if error is not None:
        sets.append("error_message=?")
        vals.append(error[:2000])
    for key in ("creator", "views", "likes"):
        if fields.get(key) is not None:
            sets.append(f"{key}=?")
            vals.append(fields[key])
    if meta:
        current = db.conn.execute("SELECT meta_json FROM refs WHERE id=?", (ref_id,)).fetchone()
        merged = _loads(current["meta_json"] if current else None, {})
        merged.update(meta)
        sets.append("meta_json=?")
        vals.append(json.dumps(merged, ensure_ascii=False))
    vals.append(ref_id)
    db.conn.execute(f"UPDATE refs SET {', '.join(sets)} WHERE id=?", vals)
    db.conn.commit()


def ref_to_dict(row: sqlite3.Row | None, full: bool = True) -> dict | None:
    if row is None:
        return None
    out = dict(row)
    out["meta"] = _loads(out.pop("meta_json", None), {})
    blueprint = _loads(out.pop("blueprint_json", None), {})
    out["viral_flag"] = bool(out["viral_flag"])
    if full:
        out["blueprint"] = blueprint
    else:
        out["has_blueprint"] = bool(blueprint)
        out["pattern"] = (blueprint.get("transferablePattern") or {}).get("summary", "")
    return out


def get_ref(db: WMVDB, ref_id: int) -> dict | None:
    return ref_to_dict(db.conn.execute("SELECT * FROM refs WHERE id=?", (ref_id,)).fetchone())


def list_refs(db: WMVDB, status: str | None = None, limit: int = 100) -> list[dict]:
    sql, params = "SELECT * FROM refs", []
    if status:
        sql += " WHERE status=?"
        params.append(status)
    rows = db.conn.execute(sql + " ORDER BY id DESC LIMIT ?", [*params, limit]).fetchall()
    return [ref_to_dict(r, full=False) for r in rows]  # type: ignore[misc]


# ── jobs ──

def create_job(db: WMVDB, kind: str, payload: dict, ref_id: int | None = None,
               script_id: int | None = None) -> int:
    if kind not in JOB_KINDS:
        raise ValueError(f"Unknown job kind {kind!r}; expected one of {JOB_KINDS}")
    cur = db.conn.execute(
        "INSERT INTO jobs(kind, payload_json, status, stage, ref_id, script_id) VALUES(?, ?, 'queued', 'queued', ?, ?)",
        (kind, json.dumps(payload), ref_id, script_id),
    )
    db.conn.commit()
    return int(cur.lastrowid)  # type: ignore[arg-type]


def claim_next_job(db: WMVDB) -> dict | None:
    """Atomically move the oldest queued job to running and return it."""
    with db.conn:
        row = db.conn.execute("SELECT id FROM jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return None
        updated = db.conn.execute(
            f"UPDATE jobs SET status='running', stage='starting', started_at={_now_sql()} "
            "WHERE id=? AND status='queued'", (row["id"],)
        ).rowcount
    return get_job(db, row["id"]) if updated else None


def set_job_stage(db: WMVDB, job_id: int, stage: str, **links: int | None) -> None:
    sets, vals = ["stage=?"], [stage]
    for key in ("ref_id", "script_id"):
        if links.get(key) is not None:
            sets.append(f"{key}=?")
            vals.append(links[key])  # type: ignore[arg-type]
    db.conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id=?", [*vals, job_id])
    db.conn.commit()


def finish_job(db: WMVDB, job_id: int, status: str, cost_usd: float = 0.0, result: dict | None = None,
               error: str | None = None) -> None:
    db.conn.execute(
        f"UPDATE jobs SET status=?, stage=?, cost_usd=cost_usd + ?, result_json=?, error=?, "
        f"finished_at={_now_sql()} WHERE id=?",
        (status, status, round(cost_usd, 6), json.dumps(result or {}), error[:2000] if error else None, job_id),
    )
    db.conn.commit()


def get_job(db: WMVDB, job_id: int) -> dict | None:
    row = db.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["payload"] = _loads(out.pop("payload_json", None), {})
    out["result"] = _loads(out.pop("result_json", None), {})
    return out


def requeue_stale_jobs(db: WMVDB) -> int:
    """Jobs left `running` by a crashed/restarted process go back to the queue."""
    n = db.conn.execute("UPDATE jobs SET status='queued', stage='requeued' WHERE status='running'").rowcount
    db.conn.commit()
    return n


# ── scripts ──

def create_script(db: WMVDB, origin: str, reference_id: int | None = None, idea_id: int | None = None,
                  city: str | None = None, created_via: str = "web", inputs: dict | None = None) -> int:
    cur = db.conn.execute(
        "INSERT INTO scripts(reference_id, idea_id, origin, status, created_via, city, input_json) "
        "VALUES(?, ?, ?, 'drafted', ?, ?, ?)",
        (reference_id, idea_id, origin, created_via, city, json.dumps(inputs or {})),
    )
    db.conn.commit()
    return int(cur.lastrowid)  # type: ignore[arg-type]


def add_script_version(db: WMVDB, script_id: int, draft: dict, report: dict, style_id: str | None,
                       status: str = "in_review") -> int:
    row = db.conn.execute("SELECT COALESCE(MAX(version), 0) FROM script_versions WHERE script_id=?",
                          (script_id,)).fetchone()
    version = int(row[0]) + 1
    db.conn.execute(
        "INSERT INTO script_versions(script_id, version, draft_json, guardrail_report_json) VALUES(?, ?, ?, ?)",
        (script_id, version, json.dumps(draft, ensure_ascii=False), json.dumps(report, ensure_ascii=False)),
    )
    db.conn.execute(
        f"UPDATE scripts SET draft_json=?, style_id=?, status=?, updated_at={_now_sql()} WHERE id=?",
        (json.dumps(draft, ensure_ascii=False), style_id, status, script_id),
    )
    db.conn.commit()
    return version


def update_script(db: WMVDB, script_id: int, **fields: Any) -> None:
    allowed = {"status", "review_notes", "hook_pick", "node_id", "style_id"}
    sets, vals = [f"updated_at={_now_sql()}"], []
    for key, value in fields.items():
        if key not in allowed:
            raise ValueError(f"cannot update scripts.{key}")
        sets.append(f"{key}=?")
        vals.append(value)
    db.conn.execute(f"UPDATE scripts SET {', '.join(sets)} WHERE id=?", [*vals, script_id])
    db.conn.commit()


def get_script(db: WMVDB, script_id: int, with_versions: bool = True) -> dict | None:
    row = db.conn.execute("SELECT * FROM scripts WHERE id=?", (script_id,)).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["draft"] = _loads(out.pop("draft_json", None), {})
    out["inputs"] = _loads(out.pop("input_json", None), {})
    if with_versions:
        versions = db.conn.execute(
            "SELECT version, draft_json, guardrail_report_json, created_at FROM script_versions "
            "WHERE script_id=? ORDER BY version", (script_id,)
        ).fetchall()
        out["versions"] = [
            {"version": v["version"], "created_at": v["created_at"], "draft": _loads(v["draft_json"], {}),
             "guardrail_report": _loads(v["guardrail_report_json"], {})}
            for v in versions
        ]
        out["guardrail_report"] = out["versions"][-1]["guardrail_report"] if out["versions"] else {}
    return out


def list_scripts(db: WMVDB, status: str | None = None, limit: int = 100) -> list[dict]:
    sql, params = "SELECT * FROM scripts", []
    if status:
        sql += " WHERE status=?"
        params.append(status)
    rows = db.conn.execute(sql + " ORDER BY id DESC LIMIT ?", [*params, limit]).fetchall()
    out = []
    for r in rows:
        draft = _loads(r["draft_json"], {})
        out.append({
            "id": r["id"], "status": r["status"], "origin": r["origin"], "reference_id": r["reference_id"],
            "idea_id": r["idea_id"], "style_id": r["style_id"], "city": r["city"], "hook_pick": r["hook_pick"],
            "conceptTitle": draft.get("conceptTitle", ""), "passed": draft.get("_passed"),
            "created_at": r["created_at"], "updated_at": r["updated_at"],
        })
    return out
