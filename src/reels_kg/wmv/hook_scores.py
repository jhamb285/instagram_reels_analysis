"""Hook scores in the DB (table `hook_scores`), replacing the blob embedded in library.html.

New and edited hooks are scored by our own deterministic scorer (`hook_scorer`, marked `"scorer": "wmv-1"` in the
stored JSON). The 56 older rows came from a third-party scorer; they are imported from the blob and never
overwritten. Entries are stored in the shape the page uses:
{score, verdict, weakest, checks, flags, fix, options, carousel?, scorer?}.
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from . import hook_scorer, store
from .db import WMVDB

BLOB_RE = re.compile(r'<script type="application/json" id="hook-scores">(.*?)</script>', re.S)
_ENTRY_KEYS = ("score", "verdict", "weakest", "checks", "flags", "fix", "options", "carousel", "scorer")


def norm(line: str) -> str:
    """The lookup key: quotes and case ignored. Same rule as library.html's hsKey and build_hook_scores.key."""
    text = (line or "").strip().strip("“”\"").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return text.strip().lower()


def score_line(line: str) -> dict | None:
    """Score one hook line with our own scorer. None for an empty line."""
    return hook_scorer.score_hook(line)


def _entry(row: dict) -> dict:
    out = {key: row[key] for key in _ENTRY_KEYS if key in row}
    out.setdefault("verdict", "")
    out.setdefault("weakest", "")
    out.setdefault("checks", {})
    out.setdefault("flags", [])
    out.setdefault("fix", "")
    out.setdefault("options", [])
    return out


def get(db: WMVDB, line: str) -> dict | None:
    """The stored score entry for a line, in the page's blob shape, or None."""
    try:
        row = db.conn.execute("SELECT * FROM hook_scores WHERE norm_line=?", (norm(line),)).fetchone()
    except sqlite3.OperationalError:  # the table does not exist yet
        store.ensure_schema(db)
        row = db.conn.execute("SELECT * FROM hook_scores WHERE norm_line=?", (norm(line),)).fetchone()
    if row is None:
        return None
    packed = _loads(row["checks_json"])
    extra = _loads(row["options_json"])
    entry = {"score": row["score"], "verdict": row["verdict"] or "", "weakest": packed.get("weakest", ""),
             "checks": packed.get("checks", {}), "flags": packed.get("flags", []),
             "fix": extra.get("fix", ""), "options": extra.get("options", [])}
    if packed.get("carousel"):
        entry["carousel"] = True
    if packed.get("scorer"):
        entry["scorer"] = packed["scorer"]
    return entry


def put(db: WMVDB, line: str, result: dict, commit: bool = True) -> None:
    """Store (or replace) the score entry for a line."""
    store.ensure_schema(db)
    entry = _entry(result)
    packed = {"checks": entry["checks"], "weakest": entry["weakest"], "flags": entry["flags"]}
    if entry.get("carousel"):
        packed["carousel"] = True
    if entry.get("scorer"):
        packed["scorer"] = entry["scorer"]
    db.conn.execute(
        "INSERT INTO hook_scores(norm_line, line, score, verdict, checks_json, options_json, updated_at) "
        "VALUES(?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%SZ','now')) "
        "ON CONFLICT(norm_line) DO UPDATE SET line=excluded.line, score=excluded.score, verdict=excluded.verdict, "
        "checks_json=excluded.checks_json, options_json=excluded.options_json, updated_at=excluded.updated_at",
        (norm(line), line.strip(), entry.get("score"), entry["verdict"],
         json.dumps(packed, ensure_ascii=False), json.dumps({"fix": entry["fix"], "options": entry["options"]},
                                                           ensure_ascii=False)))
    if commit:
        db.conn.commit()


def ensure(db: WMVDB, line: str) -> dict | None:
    """The stored score, scoring and storing the line first when it has none yet (None if it cannot be scored)."""
    have = get(db, line)
    if have is not None:
        return have
    result = score_line(line)
    if result is None:
        return None
    put(db, line, result)
    return get(db, line)


def _loads(raw: str | None) -> dict:
    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def read_blob(html_path: Path | str) -> dict[str, dict]:
    """The {normalised line: entry} object embedded in library.html (empty when there is none)."""
    match = BLOB_RE.search(Path(html_path).read_text(encoding="utf-8"))
    if match is None:
        return {}
    try:
        data = json.loads(match.group(1).replace("<\\/", "</"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def import_blob(db: WMVDB, html_path: Path | str) -> dict[str, int]:
    """Load the embedded blob into the table. Idempotent: a line whose stored entry already matches is left alone.
    Returns {"imported": new lines, "updated": changed lines, "unchanged": untouched lines}."""
    counts = {"imported": 0, "updated": 0, "unchanged": 0}
    for key, entry in read_blob(html_path).items():
        if not isinstance(entry, dict) or "score" not in entry:
            continue
        have = get(db, key)
        wanted = _entry(entry)
        if have is not None and _same(have, wanted):
            counts["unchanged"] += 1
            continue
        put(db, key, entry, commit=False)
        counts["updated" if have is not None else "imported"] += 1
    db.conn.commit()
    return counts


def _same(have: dict, wanted: dict) -> bool:
    return all(have.get(k) == wanted.get(k) for k in _ENTRY_KEYS if k != "carousel") and bool(have.get("carousel")) == bool(
        wanted.get("carousel"))


def _idea_hook_lines(db: WMVDB) -> list[str]:
    from . import ideas_store

    return [h["line"] for idea in ideas_store.list_ideas(db, {}, limit=100_000) for h in idea["hooks"] if h.get("line")]


def _carousel_cover_lines(db: WMVDB) -> list[str]:
    lines: list[str] = []
    rows = db.conn.execute("SELECT s.draft_json AS d FROM scripts s WHERE COALESCE(s.kind,'reel')='carousel' "
                           "UNION ALL SELECT v.draft_json FROM script_versions v JOIN scripts s ON s.id=v.script_id "
                           "WHERE COALESCE(s.kind,'reel')='carousel'").fetchall()
    for row in rows:
        hooks = _loads(row["d"]).get("hooks")
        lines += [str(h.get("cover") or "") for h in hooks if isinstance(h, dict)] if isinstance(hooks, list) else []
    return [line for line in lines if line.strip()]


def rescore_missing(db: WMVDB) -> int:
    """Score every idea hook line and carousel cover hook that has no row yet. Existing rows are never touched.
    Returns the number of rows added."""
    store.ensure_schema(db)
    added = 0
    for line in dict.fromkeys(_idea_hook_lines(db) + _carousel_cover_lines(db)):
        if get(db, line) is not None:
            continue
        result = score_line(line)
        if result is not None:
            put(db, line, result, commit=False)
            added += 1
    db.conn.commit()
    return added


def count(db: WMVDB) -> int:
    store.ensure_schema(db)
    return int(db.conn.execute("SELECT COUNT(*) FROM hook_scores").fetchone()[0])
