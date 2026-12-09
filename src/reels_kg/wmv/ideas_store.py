"""Ideas as the building block: the single place that reads and writes idea fields.

An idea is a mind-map node (`nodes.type='idea'`); everything the idea page needs lives in `meta_json`
(number, content type, pillar, hooks, stage, ...). Writing goes through this module so numbering, the
hook shape and the mind-map edges stay consistent, whether the idea came from discovery, a reel, a form
or the backfill.

Feature ideas are the nodes whose `source_file` is `wmv:ideas` (discovery) or `wmv:idea-store` (made
here). The "KILL table" ideas from `ingest_md` are other idea nodes and are never listed.

Hooks are a list of `{id, type, line, sub, built?, pick?}` kept in `meta.hook_list`. Ideas stored before
this module hold `meta.hooks` as `{A, B, C}` strings; `to_public` converts them on read without
rewriting. When a hook is edited on such an idea the old dict is kept in step so the current Ideas page
keeps working.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import script_timing, store
from .db import WMVDB, normalize_title

IDEA_SOURCE = "wmv:ideas"  # written by ideas.discover
STORE_SOURCE = "wmv:idea-store"  # manual, from a reel, backfill
FEATURE_SOURCES = (IDEA_SOURCE, STORE_SOURCE)

CONTENT_TYPES = ("reel", "carousel", "either")
STAGES = ("idea", "scripted", "storyboarded", "building", "made", "posted")
ORIGINS = ("discover", "reel", "manual", "backfill")
OUTPUT_KINDS = ("video", "carousel")
OUTPUT_CUTS = ("full", "hook", "test", "study", "")

NUMBER_KEY = "idea_next_number"
OUTPUT_NUMBER_KEYS = {"video": "output_next_video", "carousel": "output_next_carousel"}

LEGACY_HOOK_TYPES = {"A": "question", "B": "behaviour", "C": "in_medias_res"}

# idea field -> (node type it may point at, edge type written when the name matches a node)
EDGE_FIELDS: dict[str, tuple[str, str]] = {
    "pillar": ("pillar", "uses_psychology"),
    "emotion": ("emotion", "evokes_emotion"),
    "persona": ("persona", "targets_persona"),
    "angle": ("angle", "derived_from"),
    "format": ("format", "derived_from"),
}

TEXT_FIELDS = ("pitch", "content_type", "pillar", "emotion", "format", "storyline", "series", "persona",
               "angle", "city_scope", "origin", "stage", "notes", "external_key", "pick")
HOOK_KEYS = ("id", "type", "line", "sub", "built", "pick", "visual", "format")
HOOK_TEXT_EXTRAS = ("visual", "format")  # optional: what the hook shows, and its format (recovered videos)


class IdeaError(ValueError):
    """A request the idea store cannot honour (unknown idea, bad value)."""


# ── schema / helpers ──

def _ensure(db: WMVDB) -> None:
    have = {r[0] for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if not {"idea_outputs", "hook_scores", "build_requests", "storyboards"} <= have:
        store.ensure_schema(db)
        return
    scripts = {r[1] for r in db.conn.execute("PRAGMA table_info(scripts)").fetchall()}
    refs = {r[1] for r in db.conn.execute("PRAGMA table_info(refs)").fetchall()}
    outputs = {r[1] for r in db.conn.execute("PRAGMA table_info(idea_outputs)").fetchall()}
    if not {"kind", "build_key"} <= scripts or "meta_json" not in refs or not {"stale", "seq", "state"} <= outputs:
        store.ensure_schema(db)


def ensure(db: WMVDB) -> None:
    """Make sure the scripts/refs/idea_outputs columns and tables this module needs exist."""
    _ensure(db)


def _loads(raw: str | None) -> dict:
    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _dumps(meta: dict) -> str:
    return json.dumps(meta, ensure_ascii=False, sort_keys=True)


def _idea_row(db: WMVDB, idea_id: int) -> sqlite3.Row:
    row = db.get_node(idea_id)
    if row is None or row["type"] != "idea":
        raise IdeaError(f"Idea {idea_id} not found")
    return row


def code_for(number: int | None) -> str:
    return f"I-{number:03d}" if number else ""


def unique_title(db: WMVDB, title: str, own_id: int | None = None) -> str:
    candidate, i = title.strip(), 2
    while True:
        row = db.find_node("idea", candidate)
        if row is None or row["id"] == own_id:
            return candidate
        candidate, i = f"{title.strip()} ({i})", i + 1


def _body(pitch: str, hooks: list[dict]) -> str:
    return "\n".join([pitch, *(f"{h['id'].upper()}: {h['line']}" for h in hooks)]).strip()


# ── numbering ──

def _next_counter(db: WMVDB, key: str, floor: int, commit: bool) -> int:
    row = db.conn.execute("SELECT value FROM wmv_meta WHERE key=?", (key,)).fetchone()
    value = max(int(row[0]) if row else 1, floor + 1, 1)
    db.conn.execute("INSERT OR REPLACE INTO wmv_meta(key, value) VALUES(?, ?)", (key, str(value + 1)))
    if commit:
        db.conn.commit()
    return value


def _highest_idea_number(db: WMVDB) -> int:
    rows = db.conn.execute(
        "SELECT json_extract(meta_json, '$.number') AS n FROM nodes WHERE type='idea' AND json_valid(meta_json)"
    ).fetchall()
    return max((int(r["n"]) for r in rows if isinstance(r["n"], int)), default=0)


def next_number(db: WMVDB, commit: bool = True) -> int:
    """The next idea number. The counter only ever goes up, so a deleted idea's number is never reused."""
    return _next_counter(db, NUMBER_KEY, _highest_idea_number(db), commit)


def assign_number(db: WMVDB, idea_id: int, commit: bool = True) -> int:
    row = _idea_row(db, idea_id)
    meta = _loads(row["meta_json"])
    if isinstance(meta.get("number"), int):
        return meta["number"]
    meta["number"] = next_number(db, commit=False)
    _write(db, idea_id, meta=meta, commit=commit)
    return meta["number"]


# ── reading ──

def convert_hooks(meta: dict) -> list[dict]:
    """The hooks as a list of {id, type, line, sub, built?, pick?}; legacy {A,B,C} strings are converted."""
    listed = meta.get("hook_list")
    if isinstance(listed, list):
        return [_clean_hook(h) for h in listed if isinstance(h, dict) and str(h.get("line", "")).strip()]
    legacy = meta.get("hooks")
    if isinstance(legacy, dict):
        return [{"id": str(k).lower(), "type": LEGACY_HOOK_TYPES.get(str(k).upper(), ""), "line": str(v), "sub": ""}
                for k, v in legacy.items() if str(v).strip()]
    if isinstance(legacy, list):
        return [_clean_hook(h) for h in legacy if isinstance(h, dict) and str(h.get("line", "")).strip()]
    return []


def _clean_hook(raw: dict) -> dict:
    out = {"id": str(raw.get("id") or "").strip().lower(), "type": str(raw.get("type") or "").strip(),
           "line": str(raw.get("line") or "").strip(), "sub": str(raw.get("sub") or "").strip()}
    for flag in ("built", "pick"):
        if raw.get(flag) is not None:
            out[flag] = bool(raw[flag])
    for key in HOOK_TEXT_EXTRAS:
        if str(raw.get(key) or "").strip():
            out[key] = str(raw[key]).strip()
    return out


def to_public(row: sqlite3.Row) -> dict:
    """A node row as the idea shape. Missing fields get defaults; nothing is written."""
    meta = _loads(row["meta_json"])
    number = meta.get("number") if isinstance(meta.get("number"), int) else None
    discovered = row["source_file"] == IDEA_SOURCE
    out: dict[str, Any] = {"id": row["id"], "number": number, "code": code_for(number), "title": row["title"],
                           "status": row["status"], "created_at": row["created_at"], "updated_at": row["updated_at"],
                           "hooks": convert_hooks(meta), "ref_id": meta.get("ref_id"), "extra": meta.get("extra") or {},
                           "source_file": row["source_file"]}
    for key in TEXT_FIELDS:
        out[key] = str(meta.get(key) or "")
    out["content_type"] = out["content_type"] if out["content_type"] in CONTENT_TYPES else "either"
    out["origin"] = out["origin"] or ("discover" if discovered else "manual")
    out["stage"] = out["stage"] if out["stage"] in STAGES else "idea"
    out["external_key"] = out["external_key"] or None  # type: ignore[assignment]
    return out


def is_feature_idea(row: sqlite3.Row | None) -> bool:
    return row is not None and row["type"] == "idea" and row["source_file"] in FEATURE_SOURCES


def find_by_key(db: WMVDB, external_key: str) -> int | None:
    rows = db.find_nodes_by_meta("idea", "external_key", external_key)
    return int(rows[0]["id"]) if rows else None


def list_ideas(db: WMVDB, filters: dict | None = None, limit: int = 500) -> list[dict]:
    """Feature ideas, newest number first. Filters: q, content_type, stage, pillar, emotion, format,
    storyline, series, origin (exact, case-insensitive; q is a substring of title/pitch/hooks/notes)."""
    filters = {k: v for k, v in (filters or {}).items() if v not in (None, "")}
    marks = ",".join("?" * len(FEATURE_SOURCES))
    rows = db.conn.execute(
        f"SELECT * FROM nodes WHERE type='idea' AND source_file IN ({marks}) AND status != 'rejected' "
        "ORDER BY id DESC", FEATURE_SOURCES).fetchall()
    ideas = [to_public(r) for r in rows]
    needle = str(filters.pop("q", "")).strip().lower()
    if needle:
        ideas = [i for i in ideas if needle in " ".join(
            [i["title"], i["pitch"], i["notes"], *(h["line"] for h in i["hooks"])]).lower()]
    for key, want in filters.items():
        if key not in ("content_type", "stage", "pillar", "emotion", "format", "storyline", "series", "origin"):
            raise IdeaError(f"Cannot filter ideas by {key!r}")
        ideas = [i for i in ideas if str(i[key]).lower() == str(want).lower()]
    ideas.sort(key=lambda i: (i["number"] or 0, i["id"]), reverse=True)
    return ideas[:limit]


def get_idea(db: WMVDB, idea_id: int) -> dict:
    """The idea plus its scripts summary, outputs, source reel/ref and mind-map links."""
    _ensure(db)
    row = _idea_row(db, idea_id)
    out = to_public(row)
    out["scripts"] = _scripts_summary(db, idea_id)
    out["outputs"] = outputs_with_posts(db, list_outputs(db, idea_id))
    out["source"] = _source(db, out["ref_id"], idea_id)
    out["links"] = [dict(r) for r in db.conn.execute(
        "SELECT e.type AS edge, n.id, n.type, n.title FROM edges e JOIN nodes n ON n.id=e.dst "
        "WHERE e.src=? ORDER BY n.type, n.title", (idea_id,)).fetchall()]
    return out


def _scripts_summary(db: WMVDB, idea_id: int) -> list[dict]:
    rows = db.conn.execute(
        "SELECT s.id, s.kind, s.city, s.label, s.status, s.style_id, s.origin, s.hook_pick, s.draft_json, "
        "s.updated_at, s.build_key, (SELECT COUNT(*) FROM script_versions v WHERE v.script_id=s.id) AS versions "
        "FROM scripts s WHERE s.idea_id=? ORDER BY s.id", (idea_id,)).fetchall()
    out = []
    for r in rows:
        draft = _loads(r["draft_json"])
        out.append({"id": r["id"], "kind": r["kind"] or "reel", "city": r["city"], "label": r["label"],
                    "status": r["status"], "style_id": r["style_id"], "origin": r["origin"],
                    "hook_pick": r["hook_pick"], "versions": r["versions"], "updated_at": r["updated_at"],
                    "build_key": r["build_key"], "recovered": bool(draft.get("recovered")),
                    **(script_timing.analyse(draft.get("lines"), draft.get("recovered")) if (r["kind"] or "reel") == "reel"
                       else {}),
                    "title": draft.get("conceptTitle") or draft.get("title") or "",
                    "studio_id": draft.get("id") if (r["kind"] or "reel") == "carousel" else None})
    return out


def _source(db: WMVDB, ref_id: int | None, idea_id: int) -> dict | None:
    reel = db.conn.execute(
        "SELECT n.id, n.title FROM edges e JOIN nodes n ON n.id=e.dst WHERE e.src=? AND e.type='derived_from' "
        "AND n.type='reel' ORDER BY e.id LIMIT 1", (idea_id,)).fetchone()
    ref = store.get_ref(db, int(ref_id)) if ref_id else None
    if reel is None and ref is None:
        return None
    return {"reel_node": dict(reel) if reel else None,
            "ref": {k: ref[k] for k in ("id", "url", "platform", "creator", "status")} if ref else None}


# ── writing ──

def _write(db: WMVDB, idea_id: int, *, title: str | None = None, body: str | None = None,
           meta: dict | None = None, status: str | None = None, commit: bool = True) -> None:
    sets, vals = ["updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')"], []
    if title is not None:
        sets += ["title=?", "norm_title=?"]
        vals += [title.strip(), normalize_title(title)]
    if body is not None:
        sets.append("body=?")
        vals.append(body)
    if meta is not None:
        sets.append("meta_json=?")
        vals.append(_dumps(meta))
    if status is not None:
        sets.append("status=?")
        vals.append(status)
    db.conn.execute(f"UPDATE nodes SET {', '.join(sets)} WHERE id=?", [*vals, idea_id])
    if commit:
        db.conn.commit()


def _check_choice(field: str, value: str, allowed: tuple[str, ...]) -> None:
    if value and value not in allowed:
        raise IdeaError(f"{field} must be one of {list(allowed)}")


def _prepare(fields: dict) -> dict:
    """Validate and normalise incoming idea fields (text trimmed, hooks cleaned)."""
    clean: dict[str, Any] = {}
    for key, value in fields.items():
        if key in TEXT_FIELDS:
            clean[key] = str(value or "").strip()
        elif key == "hooks":
            clean[key] = _prepare_hooks(value)
        elif key == "extra":
            clean[key] = dict(value) if isinstance(value, dict) else {}
        elif key in ("ref_id", "number"):
            clean[key] = int(value) if value not in (None, "") else None
        elif key not in ("title", "status"):
            raise IdeaError(f"Unknown idea field {key!r}")
    _check_choice("content_type", clean.get("content_type", ""), CONTENT_TYPES)
    _check_choice("stage", clean.get("stage", ""), STAGES)
    _check_choice("origin", clean.get("origin", ""), ORIGINS)
    return clean


def _prepare_hooks(raw: Any) -> list[dict]:
    hooks: list[dict] = []
    for item in raw or []:
        hook = _clean_hook({"line": item} if isinstance(item, str) else item)
        if not hook["line"]:
            continue
        hook["id"] = hook["id"] or _free_hook_id(hooks)
        hooks.append(hook)
    return hooks


def _free_hook_id(hooks: list[dict]) -> str:
    used = {h["id"] for h in hooks}
    for letter in "abcdefghijklmnopqrstuvwxyz":
        if letter not in used:
            return letter
    n = len(used) + 1
    while f"h{n}" in used:
        n += 1
    return f"h{n}"


def create_idea(db: WMVDB, title: str, *, source_file: str = STORE_SOURCE, status: str = "active",
                commit: bool = True, **fields: Any) -> int:
    """Create a numbered idea. `fields` are the idea fields (pitch, content_type, pillar, hooks, origin, ...)."""
    if not title or not title.strip():
        raise IdeaError("An idea needs a title")
    _ensure(db)
    clean = _prepare(fields)
    clean.setdefault("content_type", "either")
    clean["content_type"] = clean["content_type"] or "either"
    clean["origin"] = clean.get("origin") or "manual"
    clean["stage"] = clean.get("stage") or "idea"
    hooks = clean.pop("hooks", [])
    meta = {k: v for k, v in clean.items() if v not in (None, "", {})}
    meta["number"] = clean.get("number") or next_number(db, commit=False)
    if hooks:
        meta["hook_list"] = hooks
    row_title = unique_title(db, title)
    cur = db.conn.execute(
        "INSERT INTO nodes(type, title, norm_title, body, status, source_file, source_anchor, meta_json) "
        "VALUES('idea', ?, ?, ?, ?, ?, ?, ?)",
        (row_title, normalize_title(row_title), _body(clean.get("pitch", ""), hooks), status, source_file,
         f"idea:{clean['origin']}", _dumps(meta)))
    idea_id = int(cur.lastrowid)  # type: ignore[arg-type]
    sync_edges(db, idea_id, commit=False)
    if commit:
        db.conn.commit()
    return idea_id


def init_discovered(db: WMVDB, idea_id: int, commit: bool = False) -> None:
    """Give a freshly stored discover idea its number, origin and stage (keeps every existing meta key)."""
    row = _idea_row(db, idea_id)
    meta = _loads(row["meta_json"])
    meta.setdefault("origin", "discover")
    meta.setdefault("stage", "idea")
    meta.setdefault("content_type", "either")
    if not isinstance(meta.get("number"), int):
        meta["number"] = next_number(db, commit=False)
    _write(db, idea_id, meta=meta, commit=commit)


def update_idea(db: WMVDB, idea_id: int, patch: dict, commit: bool = True) -> bool:
    """Apply a partial update; returns True when something changed. `title` and `status` are columns."""
    row = _idea_row(db, idea_id)
    patch = dict(patch)
    title = patch.pop("title", None)
    status = patch.pop("status", None)
    clean = _prepare(patch)
    meta = _loads(row["meta_json"])
    before = _dumps(meta)
    hooks = clean.pop("hooks", None)
    for key, value in clean.items():
        if value in (None, "", {}):
            meta.pop(key, None)
        else:
            meta[key] = value
    if hooks is not None:
        _set_hooks(meta, hooks)
    changed = before != _dumps(meta)
    new_title = None
    if title is not None and title.strip() and normalize_title(title) != row["norm_title"]:
        new_title = unique_title(db, title, own_id=idea_id)
    new_status = status if status is not None and status != row["status"] else None
    if not (changed or new_title or new_status):
        return False
    body = _body(str(meta.get("pitch", "")), convert_hooks(meta)) if changed else None
    _write(db, idea_id, title=new_title, body=body, meta=meta if changed else None, status=new_status, commit=False)
    sync_edges(db, idea_id, commit=False)
    if commit:
        db.conn.commit()
    return True


def delete_idea(db: WMVDB, idea_id: int) -> None:
    """Remove an idea. Its scripts stay (idea_id becomes NULL); its outputs and edges go with it."""
    _idea_row(db, idea_id)
    db.conn.execute("DELETE FROM nodes WHERE id=?", (idea_id,))
    db.conn.commit()


# ── hooks ──

def _set_hooks(meta: dict, hooks: list[dict]) -> None:
    meta["hook_list"] = hooks
    if isinstance(meta.get("hooks"), dict):  # keep the old A/B/C view of a discover idea in step
        meta["hooks"] = {h["id"].upper(): h["line"] for h in hooks if h["id"] in ("a", "b", "c")}


def _hooks_of(db: WMVDB, idea_id: int) -> tuple[dict, list[dict]]:
    meta = _loads(_idea_row(db, idea_id)["meta_json"])
    return meta, convert_hooks(meta)


def _save_hooks(db: WMVDB, idea_id: int, meta: dict, hooks: list[dict]) -> None:
    _set_hooks(meta, hooks)
    _write(db, idea_id, body=_body(str(meta.get("pitch", "")), hooks), meta=meta)


def add_hook(db: WMVDB, idea_id: int, line: str, type: str = "", sub: str = "", **flags: Any) -> dict:  # noqa: A002
    meta, hooks = _hooks_of(db, idea_id)
    hook = _clean_hook({"id": flags.pop("id", "") or _free_hook_id(hooks), "type": type, "line": line, "sub": sub, **flags})
    if not hook["line"]:
        raise IdeaError("A hook needs a line")
    if any(h["id"] == hook["id"] for h in hooks):
        raise IdeaError(f"Hook {hook['id']!r} already exists on this idea")
    _save_hooks(db, idea_id, meta, [*hooks, hook])
    return hook


def update_hook(db: WMVDB, idea_id: int, hook_id: str, patch: dict) -> dict:
    meta, hooks = _hooks_of(db, idea_id)
    target = next((h for h in hooks if h["id"] == hook_id), None)
    if target is None:
        raise IdeaError(f"Hook {hook_id!r} not found")
    unknown = set(patch) - set(HOOK_KEYS)
    if unknown or "id" in patch:
        raise IdeaError(f"Cannot change hook field(s) {sorted(unknown | ({'id'} & set(patch)))}")
    target.update(_clean_hook({**target, **patch}))
    if not target["line"]:
        raise IdeaError("A hook needs a line")
    _save_hooks(db, idea_id, meta, hooks)
    return target


def delete_hook(db: WMVDB, idea_id: int, hook_id: str) -> None:
    meta, hooks = _hooks_of(db, idea_id)
    kept = [h for h in hooks if h["id"] != hook_id]
    if len(kept) == len(hooks):
        raise IdeaError(f"Hook {hook_id!r} not found")
    _save_hooks(db, idea_id, meta, kept)


def star_hook(db: WMVDB, idea_id: int, hook_id: str) -> list[dict]:
    """Make one hook the idea's pick (the star); every other hook loses its pick."""
    meta, hooks = _hooks_of(db, idea_id)
    if not any(h["id"] == hook_id for h in hooks):
        raise IdeaError(f"Hook {hook_id!r} not found")
    for hook in hooks:
        if hook["id"] == hook_id:
            hook["pick"] = True
        else:
            hook.pop("pick", None)
    _save_hooks(db, idea_id, meta, hooks)
    return hooks


# ── mind-map edges ──

def resolve_node(db: WMVDB, node_type: str, value: Any) -> int | None:
    """A node of `node_type` named by id, exact title, or (angles) code like 'A10'."""
    if value in (None, ""):
        return None
    if isinstance(value, int) or str(value).isdigit():
        row = db.get_node(int(value))
        return int(row["id"]) if row is not None and row["type"] == node_type else None
    row = db.find_node(node_type, str(value))
    if row is not None:
        return int(row["id"])
    if node_type == "angle":
        matches = db.find_nodes_by_meta("angle", "code", str(value).strip().upper())
        return int(matches[0]["id"]) if matches else None
    return None


def sync_edges(db: WMVDB, idea_id: int, commit: bool = True) -> int:
    """Write idea -> node edges for the pillar/emotion/persona/angle/format names that match a node.
    Unknown names stay plain strings in meta. Edges this method wrote earlier are replaced."""
    meta = _loads(_idea_row(db, idea_id)["meta_json"])
    written = 0
    for field, (node_type, edge_type) in EDGE_FIELDS.items():
        evidence = f"idea field: {field}"
        db.conn.execute("DELETE FROM edges WHERE src=? AND evidence=?", (idea_id, evidence))
        target = resolve_node(db, node_type, meta.get(field))
        if target is not None and db.upsert_edge(idea_id, target, edge_type, evidence=evidence, commit=False):
            written += 1
    if commit:
        db.conn.commit()
    return written


def link_reel(db: WMVDB, idea_id: int, reel_node_id: int | None = None, ref_id: int | None = None) -> bool:
    """Record where the idea came from: a derived_from edge idea -> reel node, and meta.ref_id."""
    _ensure(db)
    row = _idea_row(db, idea_id)
    meta = _loads(row["meta_json"])
    if ref_id is not None:
        ref = store.get_ref(db, ref_id)
        if ref is None:
            raise IdeaError(f"Reference {ref_id} not found")
        reel_node_id = reel_node_id or (ref["meta"] or {}).get("reel_node_id")
        meta["ref_id"] = int(ref_id)
    changed = False
    if reel_node_id is not None:
        reel = db.get_node(int(reel_node_id))
        if reel is None or reel["type"] != "reel":
            raise IdeaError(f"Reel node {reel_node_id} not found")
        have = db.conn.execute("SELECT 1 FROM edges WHERE src=? AND dst=? AND type='derived_from'",
                               (idea_id, reel["id"])).fetchone()
        db.upsert_edge(idea_id, int(reel["id"]), "derived_from", evidence="idea source reel", commit=False)
        changed = have is None
    if _dumps(meta) != _dumps(_loads(row["meta_json"])):
        _write(db, idea_id, meta=meta, commit=False)
        changed = True
    db.conn.commit()
    return changed


# ── outputs (what was made from an idea) ──

def video_catalogue_numbers(catalog: dict | None = None) -> dict[str, int]:
    """The two-digit number each video shows on the Library wall: its place in concept order, then
    kind order, then hook letter (the order `library.wall` sorts and library.html counts in)."""
    from . import library
    cat = catalog or library.catalog()
    kind_order = {k: i for i, k in enumerate(cat["kinds"])}
    concept_order = {c["id"]: i for i, c in enumerate(cat["concepts"])}
    items = sorted(cat["items"], key=lambda i: (concept_order[i["concept"]], kind_order[i["kind"]], i.get("hook", "")))
    return {item["file"]: n for n, item in enumerate(items, 1)}


def _output_number(db: WMVDB, kind: str, key: str, number: int | None) -> int:
    if number:
        return number
    same = db.conn.execute("SELECT number FROM idea_outputs WHERE kind=? AND key=? AND number IS NOT NULL LIMIT 1",
                           (kind, key)).fetchone()
    if same:
        return int(same["number"])
    if kind == "video":
        known = video_catalogue_numbers().get(key)
        if known:
            return known
    top = db.conn.execute("SELECT COALESCE(MAX(number), 0) FROM idea_outputs WHERE kind=?", (kind,)).fetchone()[0]
    floor = max(int(top), len(video_catalogue_numbers())) if kind == "video" else int(top)
    return _next_counter(db, OUTPUT_NUMBER_KEYS[kind], floor, commit=False)


def piece_code(idea_number: int | None, seq: int | None) -> str:
    """A content piece as shown everywhere: its idea's number and its place under the idea, e.g. 17.2."""
    return f"{idea_number}.{seq}" if idea_number and seq else ""


def _seq_key(idea_id: int) -> str:
    return f"piece_seq_{idea_id}"


def reserve_piece_seq(db: WMVDB, idea_id: int, commit: bool = True) -> int:
    """Take the idea's next piece number now (a build reserves the code its video will get). Never reused."""
    _ensure(db)
    top = db.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM idea_outputs WHERE idea_id=?", (idea_id,)).fetchone()[0]
    return _next_counter(db, _seq_key(idea_id), int(top), commit=commit)


def _piece_seq(db: WMVDB, idea_id: int, kind: str, key: str, city: str) -> int:
    """The seq of a piece (idea, kind, key, city): its existing one, else the idea's next (never reused)."""
    row = db.conn.execute("SELECT seq FROM idea_outputs WHERE idea_id=? AND kind=? AND key=? AND city=? "
                          "AND seq IS NOT NULL LIMIT 1", (idea_id, kind, key, city)).fetchone()
    if row:
        return int(row["seq"])
    top = db.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM idea_outputs WHERE idea_id=?", (idea_id,)).fetchone()[0]
    return _next_counter(db, _seq_key(idea_id), int(top), commit=False)


def _default_cut(kind: str, cut: str | None) -> str:
    return cut if cut is not None else ("full" if kind == "video" else "")


def add_output(db: WMVDB, idea_id: int, kind: str, key: str, city: str = "", design: str = "", motion: str = "",
               script_id: int | None = None, number: int | None = None, cut: str | None = None,
               hook_id: str | None = None, script_version: int | None = None, state: str = "made",
               supersedes: int | None = None, seq: int | None = None) -> dict:
    """Record a finished piece (video file or carousel id/city/design) against an idea and mark it made.
    Videos keep their Library catalogue number as the legacy number; carousels get their own sequence (one number per
    carousel id). The piece itself is numbered under its idea (seq): one per (kind, key, city), shared by designs."""
    if kind not in OUTPUT_KINDS:
        raise IdeaError(f"kind must be one of {list(OUTPUT_KINDS)}")
    if cut is not None and cut not in OUTPUT_CUTS:
        raise IdeaError(f"cut must be one of {[c for c in OUTPUT_CUTS if c]}")
    _ensure(db)
    _idea_row(db, idea_id)
    existing = db.conn.execute("SELECT * FROM idea_outputs WHERE kind=? AND key=? AND city=? AND design=?",
                               (kind, key, city, design)).fetchone()
    if existing is None:
        db.conn.execute(
            "INSERT INTO idea_outputs(idea_id, script_id, kind, key, city, design, motion, number, seq, cut, hook_id, "
            "script_version, state, supersedes) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (idea_id, script_id, kind, key, city, design, motion, _output_number(db, kind, key, number),
             seq or _piece_seq(db, idea_id, kind, key, city), _default_cut(kind, cut), hook_id or "", script_version,
             state, supersedes))
    else:
        seq = existing["seq"] if existing["idea_id"] == idea_id and existing["seq"] else _piece_seq(db, idea_id, kind, key, city)
        db.conn.execute(
            "UPDATE idea_outputs SET idea_id=?, script_id=COALESCE(?, script_id), motion=?, stale=0, seq=?, "
            "cut=COALESCE(?, cut), hook_id=COALESCE(?, hook_id), script_version=COALESCE(?, script_version) WHERE id=?",
            (idea_id, script_id, motion, seq, cut, hook_id, script_version, existing["id"]))
    db.conn.commit()
    refresh_stage(db, idea_id)
    return next(o for o in list_outputs(db, idea_id)
                if (o["kind"], o["key"], o["city"], o["design"]) == (kind, key, city, design))


def mark_outputs_stale(db: WMVDB, script_id: int, commit: bool = True) -> int:
    """The script changed after its pieces were made: flag them (a carousel's pieces are matched by key and city
    too, for outputs recorded before they knew their script). Returns how many rows were flagged."""
    _ensure(db)
    row = db.conn.execute("SELECT kind, city, draft_json FROM scripts WHERE id=?", (script_id,)).fetchone()
    if row is None:
        return 0
    cur = db.conn.execute("UPDATE idea_outputs SET stale=1 WHERE script_id=?", (script_id,))
    count = cur.rowcount
    key = _loads(row["draft_json"]).get("id")
    if (row["kind"] or "reel") == "carousel" and key and row["city"]:
        count += db.conn.execute(
            "UPDATE idea_outputs SET stale=1 WHERE kind='carousel' AND key=? AND city=? AND stale=0 "
            "AND script_id IS NULL", (key, row["city"])).rowcount
    if commit:
        db.conn.commit()
    return count


# ── piece numbering migration (idempotent) ──

_CUT_RANK = {"full": 0, "hook": 1, "test": 2, "study": 3}
_CITY_RANK = {"dubai": 0, "bangalore": 1}


def _fill_cuts(db: WMVDB, catalog: dict | None) -> None:
    """cut / hook_id / state for rows that have none: catalogue videos from their item, other videos 'full'."""
    from . import library
    cat = catalog or library.catalog()
    items = {i["file"]: i for i in cat["items"]}
    for row in db.conn.execute("SELECT id, kind, key FROM idea_outputs WHERE cut IS NULL").fetchall():
        item = items.get(row["key"]) if row["kind"] == "video" else None
        cut = (item["kind"] if item and item["kind"] in OUTPUT_CUTS else "full") if row["kind"] == "video" else ""
        db.conn.execute("UPDATE idea_outputs SET cut=?, hook_id=COALESCE(NULLIF(hook_id, ''), ?) WHERE id=?",
                        (cut, (item or {}).get("hook") or "", row["id"]))
    db.conn.execute("UPDATE idea_outputs SET hook_id='' WHERE hook_id IS NULL")
    db.conn.execute("UPDATE idea_outputs SET state='made' WHERE state IS NULL")


def _piece_order(piece: dict) -> tuple:
    return (0 if piece["kind"] == "video" else 1, _CUT_RANK.get(piece["cut"] or "", 4), (piece["hook_id"] or "").upper(),
            _CITY_RANK.get(piece["city"], 2), piece["number"] or 10**9, piece["first_id"])


def _unnumbered_pieces(db: WMVDB, idea_id: int) -> list[dict]:
    rows = db.conn.execute(
        "SELECT kind, key, city, MAX(cut) AS cut, MAX(hook_id) AS hook_id, MIN(number) AS number, MIN(id) AS first_id "
        "FROM idea_outputs WHERE idea_id=? AND seq IS NULL GROUP BY kind, key, city", (idea_id,)).fetchall()
    return sorted((dict(r) for r in rows), key=_piece_order)


def assign_piece_seqs(db: WMVDB, catalog: dict | None = None) -> int:
    """Give every piece without a seq its number under its idea. Pieces that have one are never touched, so a
    second run changes nothing. Returns how many pieces were numbered."""
    _ensure(db)
    _fill_cuts(db, catalog)
    count = 0
    ids = [r["idea_id"] for r in db.conn.execute("SELECT DISTINCT idea_id FROM idea_outputs WHERE seq IS NULL")]
    for idea_id in ids:
        for piece in _unnumbered_pieces(db, idea_id):
            seq = _piece_seq(db, idea_id, piece["kind"], piece["key"], piece["city"])
            db.conn.execute("UPDATE idea_outputs SET seq=? WHERE idea_id=? AND kind=? AND key=? AND city=? AND seq IS NULL",
                            (seq, idea_id, piece["kind"], piece["key"], piece["city"]))
            count += 1
    db.conn.commit()
    return count


def _output_dict(row: sqlite3.Row) -> dict:
    out = dict(row)
    number = out.pop("idea_number", None)
    out["idea_number"] = number if isinstance(number, int) else None
    out["legacy_code"] = legacy_code(out["kind"], out["number"])
    out["code"] = out["label"] = piece_code(out["idea_number"], out.get("seq"))
    return out


def list_outputs(db: WMVDB, idea_id: int | None = None) -> list[dict]:
    """Every output row, in numeric (idea number, seq) order; rows with no seq yet come last."""
    _ensure(db)
    sql = ("SELECT o.*, json_extract(n.meta_json, '$.number') AS idea_number FROM idea_outputs o "
           "JOIN nodes n ON n.id=o.idea_id")
    params: list = []
    if idea_id is not None:
        sql, params = sql + " WHERE o.idea_id=?", [idea_id]
    order = (" ORDER BY COALESCE(json_extract(n.meta_json, '$.number'), 1e9), o.idea_id, COALESCE(o.seq, 1e9), "
             "o.kind, o.number, o.city, o.design, o.id")
    return [_output_dict(r) for r in db.conn.execute(sql + order, params)]


def outputs_with_posts(db: WMVDB, outputs: list[dict]) -> list[dict]:
    """Each output gains `post`: {id, status, permalink} of its Instagram post, or None. A carousel post
    belongs to the output of the same city (posts are kept per item, newest wins)."""
    from . import publish  # late: publish imports library, which imports this module
    posts = publish.posts_by_item(db)
    return [{**o, "post": publish.post_for_output(posts, o["kind"], o["key"], o.get("city", ""))} for o in outputs]


def mark_posted(db: WMVDB, kind: str, key: str) -> list[int]:
    """A published post moves every idea that owns this output (kind + key) to stage posted. Returns their ids."""
    _ensure(db)
    ids = [r["idea_id"] for r in db.conn.execute(
        "SELECT DISTINCT idea_id FROM idea_outputs WHERE kind=? AND key=?", (kind, key))]
    for idea_id in ids:
        meta = _loads(_idea_row(db, idea_id)["meta_json"])
        if meta.get("stage") != "posted":
            meta["stage"] = "posted"
            _write(db, idea_id, meta=meta)
    return ids


OPEN_BUILD_STATUSES = ("queued", "claimed", "waiting_approval")


def _has_open_build(db: WMVDB, idea_id: int) -> bool:
    return db.conn.execute(
        "SELECT 1 FROM build_requests WHERE idea_id=? AND status IN ('queued','claimed','waiting_approval') LIMIT 1",
        (idea_id,)).fetchone() is not None


def _has_picked_storyboard(db: WMVDB, idea_id: int) -> bool:
    """A picked storyboard for the latest version of its script (a changed script voids an older pick)."""
    return db.conn.execute(
        "SELECT 1 FROM storyboards b WHERE b.idea_id=? AND b.picked=1 AND b.script_version="
        "(SELECT MAX(v.version) FROM script_versions v WHERE v.script_id=b.script_id) LIMIT 1", (idea_id,)).fetchone() is not None


def refresh_stage(db: WMVDB, idea_id: int, commit: bool = True) -> str:
    """idea -> scripted -> storyboarded (a picked storyboard for the latest script, no piece yet) -> building (a build
    is open) -> made (has outputs). Made and posted ideas never move back: an open build shows as a badge instead."""
    _ensure(db)
    row = _idea_row(db, idea_id)
    meta = _loads(row["meta_json"])
    current = meta.get("stage") if meta.get("stage") in STAGES else "idea"
    if current == "posted":
        return current
    made = db.conn.execute("SELECT 1 FROM idea_outputs WHERE idea_id=? LIMIT 1", (idea_id,)).fetchone()
    scripted = db.conn.execute("SELECT 1 FROM scripts WHERE idea_id=? LIMIT 1", (idea_id,)).fetchone()
    if made:
        stage = "made"
    elif _has_open_build(db, idea_id):
        stage = "building"
    elif _has_picked_storyboard(db, idea_id):
        stage = "storyboarded"
    else:
        stage = "scripted" if scripted else "idea"
    if stage != meta.get("stage"):
        meta["stage"] = stage
        _write(db, idea_id, meta=meta, commit=commit)
    return stage


# ── prompt text ──

def describe(idea: dict) -> str:
    """The idea as a plain-text block for an LLM prompt (public shape in, no hook scores or ids)."""
    lines = [f"Title: {idea['title']}", f"Pitch: {idea['pitch']}" if idea["pitch"] else ""]
    for label, key in (("Content type", "content_type"), ("Pillar", "pillar"), ("Emotion", "emotion"),
                       ("Format", "format"), ("Storyline", "storyline"), ("Persona", "persona"), ("Angle", "angle"),
                       ("Series", "series"), ("Notes", "notes")):
        if idea.get(key):
            lines.append(f"{label}: {idea[key]}")
    hooks = [f"- ({h['id']}) {h['line']}" + (f" / {h['sub']}" if h.get("sub") else "") for h in idea["hooks"]]
    if hooks:
        lines += ["Existing hook lines:", *hooks]
    return "\n".join(line for line in lines if line)


# ── mind-map payload ──

def legacy_code(kind: str, number: int | None) -> str:
    """The old Library number: V-07 for videos, C-03 for carousels. Still a valid link target."""
    if not number:
        return ""
    return f"{'V' if kind == 'video' else 'C'}-{number:02d}"


def output_code(idea_number: int | None, seq: int | None) -> str:
    """The piece number shown on cards, links and pages (17.2)."""
    return piece_code(idea_number, seq)


def annotate_graph(db: WMVDB, nodes: list[dict]) -> list[dict]:
    """Idea nodes get `stage` and `code` (in place). Non-feature ideas (the KILL table) get stage None and code ''."""
    ids = [n["id"] for n in nodes if n.get("type") == "idea"]
    if not ids:
        return nodes
    marks = ",".join("?" * len(ids))
    rows = {r["id"]: r for r in db.conn.execute(
        f"SELECT id, source_file, meta_json FROM nodes WHERE id IN ({marks})", ids)}
    for node in nodes:
        if node.get("type") != "idea":
            continue
        row = rows[node["id"]]
        meta = _loads(row["meta_json"])
        number = meta.get("number") if isinstance(meta.get("number"), int) else None
        feature = row["source_file"] in FEATURE_SOURCES
        node["code"] = code_for(number)
        node["stage"] = (meta.get("stage") if meta.get("stage") in STAGES else "idea") if feature else None
    return nodes


def node_outputs(db: WMVDB, node_id: int) -> list[dict]:
    """What was made from an idea, or from the ideas drawn from a reel: [{kind, key, number, code, idea_id, ...}]."""
    _ensure(db)
    row = db.get_node(node_id)
    if row is None:
        return []
    if row["type"] == "idea":
        idea_ids = [node_id]
    elif row["type"] == "reel":
        idea_ids = [r["src"] for r in db.conn.execute(
            "SELECT e.src FROM edges e JOIN nodes n ON n.id=e.src WHERE e.dst=? AND e.type='derived_from' "
            "AND n.type='idea'", (node_id,))]
    else:
        return []
    out = []
    for idea_id in idea_ids:
        for o in list_outputs(db, idea_id):
            out.append({"kind": o["kind"], "key": o["key"], "number": o["number"], "seq": o["seq"],
                        "code": o["code"], "legacy_code": o["legacy_code"], "city": o["city"], "design": o["design"],
                        "stale": bool(o.get("stale")), "idea_id": idea_id})
    return out


def page_links(db: WMVDB, node_id: int, outputs: list[dict] | None = None) -> dict:
    """Where the node lives on the other pages: {ideas: 'ideas#I-012', reel: 'reels#<node id>', library: 'library#V-07'}."""
    row = db.get_node(node_id)
    if row is None:
        return {}
    links: dict[str, str] = {}
    if row["type"] == "idea":
        meta = _loads(row["meta_json"])
        if isinstance(meta.get("number"), int) and row["source_file"] in FEATURE_SOURCES:
            links["ideas"] = f"ideas#{code_for(meta['number'])}"
        source = db.conn.execute(
            "SELECT n.id FROM edges e JOIN nodes n ON n.id=e.dst WHERE e.src=? AND e.type='derived_from' "
            "AND n.type='reel' ORDER BY e.id LIMIT 1", (node_id,)).fetchone()
        if source:
            links["reel"] = f"reels#{source['id']}"
    elif row["type"] == "reel":
        links["reel"] = f"reels#{node_id}"
        made = db.conn.execute(
            "SELECT n.id, n.meta_json FROM edges e JOIN nodes n ON n.id=e.src WHERE e.dst=? AND e.type='derived_from' "
            "AND n.type='idea' ORDER BY e.id LIMIT 1", (node_id,)).fetchone()
        if made and isinstance(_loads(made["meta_json"]).get("number"), int):
            links["ideas"] = f"ideas#{code_for(_loads(made['meta_json'])['number'])}"
    outputs = node_outputs(db, node_id) if outputs is None else outputs
    first = next((o for o in outputs if o["code"]), None)
    if first:
        links["library"] = f"library#{first['code']}"
    return links
