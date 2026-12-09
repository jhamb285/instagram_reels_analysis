"""Carousel scripts in the database (scripts.kind='carousel') and their stable studio ids.

A carousel script's `draft_json` is the carousel spec (SPEC.md). Its studio id is the spec's own `id`
(`a01-busiest-night`); scripts written on the site get `i<NN>-<slug>` (the kit's lint wants one series letter
plus exactly two digits, so the idea number is used only while it fits in two digits and is free). The id is
written into the spec on every save, so what the studio lists is what the Mac renders.

The studio (carousel_studio.py) reads these first and falls back to the spec files, so everything rendered
before the database held scripts keeps showing.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from . import carousel_spec, ideas_store, library, store
from .db import WMVDB

SCRIPT_LABEL = "backfill"  # the label scripts/backfill_ideas.py gives imported specs; reused so a later backfill finds them
SERIES_MAP = Path(__file__).with_name("carousel_series_map.json")
STUDIO_ID_RE = re.compile(r"^[a-z][0-9]{2}-[a-z0-9-]{1,60}$")
NEW_SERIES = "i"
SLUG_MAX = 40
FIRST_FREE_NUMBER = 10


class SyncError(ValueError):
    """The request cannot be honoured (bad id, no free id)."""


def slugify(text: str, max_len: int = SLUG_MAX) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:max_len].strip("-")
    return slug or "carousel"


def _loads(raw: str | None) -> dict:
    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _carousel_rows(db: WMVDB) -> list:
    ideas_store.ensure(db)  # a DB that only ran db.migrate() has no scripts.kind yet
    return db.conn.execute(
        "SELECT * FROM scripts WHERE kind='carousel' AND status != 'rejected' ORDER BY id").fetchall()


def specs_from_db(db: WMVDB) -> dict[str, dict[str, dict]]:
    """{studio id: {city: spec}} from the latest version of every non-rejected carousel script."""
    found: dict[str, dict[str, dict]] = {}
    for row in _carousel_rows(db):
        spec = _loads(row["draft_json"])
        cid, city = spec.get("id"), row["city"]
        if isinstance(spec.get("slides"), list) and isinstance(cid, str) and STUDIO_ID_RE.match(cid) and city:
            found.setdefault(cid, {}).setdefault(city, spec)  # the oldest script of an id and city wins
    return found


def script_ref(db: WMVDB, cid: str, city: str) -> dict | None:
    """The DB script behind a studio id and city: {script_id, idea_id, status, label}, or None for a file-only spec."""
    for row in _carousel_rows(db):
        if row["city"] == city and _loads(row["draft_json"]).get("id") == cid:
            return {"script_id": row["id"], "idea_id": row["idea_id"], "status": row["status"], "label": row["label"]}
    return None


def _used_prefixes(db: WMVDB, extra: set[str] | None = None) -> set[str]:
    from . import carousel_studio as studio

    ids = set(specs_from_db(db)) | set(studio._load_specs()) | set(library.carousels()) | (extra or set())  # noqa: SLF001
    try:
        ids |= {c["id"] for c in json.loads(SERIES_MAP.read_text(encoding="utf-8")).get("concepts", [])}
    except (OSError, ValueError):
        pass
    return {i.split("-")[0] for i in ids}


def new_studio_id(db: WMVDB, title: str, idea_number: int | None = None) -> str:
    """`i<NN>-<slug>`: the idea number when it is two digits and free, else the first free number from 10."""
    taken = _used_prefixes(db)
    wanted = [idea_number] if idea_number and 1 <= idea_number <= 99 else []
    for number in [*wanted, *range(FIRST_FREE_NUMBER, 100)]:
        if f"{NEW_SERIES}{number:02d}" not in taken:
            return f"{NEW_SERIES}{number:02d}-{slugify(title)}"
    raise SyncError("No free carousel ids left in series I")


def variant_id(db: WMVDB, base_id: str, label: str) -> str:
    """An id for a duplicate: the original id plus the label's slug (and a counter when that is taken)."""
    taken = set(specs_from_db(db))
    suffix = slugify(label, 20)
    candidate, n = f"{base_id}-{suffix}"[:64].strip("-"), 2
    while candidate in taken or candidate == base_id:
        candidate = f"{base_id}-{suffix}"[:60].strip("-") + f"-{n}"
        n += 1
    return candidate


def ensure_spec_ids(db: WMVDB, script_id: int, spec: dict, city: str | None = None) -> dict:
    """The spec with its `id`, `series` and `city` set (id from the spec, else from the idea number and title)."""
    out = dict(spec)
    cid = out.get("id")
    if not (isinstance(cid, str) and STUDIO_ID_RE.match(cid)):
        row = db.conn.execute("SELECT idea_id, city FROM scripts WHERE id=?", (script_id,)).fetchone()
        number = None
        if row and row["idea_id"]:
            idea_row = db.get_node(row["idea_id"])
            number = ideas_store.to_public(idea_row)["number"] if idea_row is not None else None
        out["id"] = new_studio_id(db, str(out.get("title") or "carousel"), number)
        out["series"] = out["id"][0].upper()
    elif not out.get("series"):
        out["series"] = cid[0].upper()
    if city:
        out["city"] = city
    return out


def ensure_idea_ids(db: WMVDB, idea_id: int) -> int:
    """Give every carousel script of an idea a studio id (saved as a new version). Returns how many were fixed."""
    fixed = 0
    for row in db.conn.execute("SELECT id, city, draft_json, status FROM scripts WHERE idea_id=? AND kind='carousel' "
                               "ORDER BY id", (idea_id,)).fetchall():
        spec = _loads(row["draft_json"])
        if not isinstance(spec.get("slides"), list):
            continue
        if isinstance(spec.get("id"), str) and STUDIO_ID_RE.match(spec["id"]) and spec.get("city") == row["city"]:
            continue
        fixed_spec = ensure_spec_ids(db, row["id"], spec, row["city"])
        store.add_script_version(db, row["id"], fixed_spec, carousel_spec.report(fixed_spec, row["city"]), None,
                                 status=row["status"])
        fixed += 1
    return fixed


# ── upsert from a spec file (the Mac's --sync-specs, the backfill's rule) ──

def _first_line(text: Any) -> str:
    return next((ln.strip() for ln in str(text or "").splitlines() if ln.strip()), "")[:240]


def _idea_fields(spec: dict, city: str) -> dict:
    cid = spec["id"]
    hooks = [{"id": h.get("id", ""), "type": h.get("type", ""), "line": h.get("cover", ""), "sub": h.get("sub") or ""}
             for h in spec.get("hooks", []) if isinstance(h, dict)]
    return {"content_type": "carousel", "series": str(spec.get("series") or cid[:1]).upper(), "storyline": spec.get("shape", ""),
            "format": spec.get("mechanic", ""), "angle": spec.get("angle", ""), "pillar": spec.get("pillar", ""),
            "persona": spec.get("persona") or "", "pitch": _first_line(spec.get("caption")), "city_scope": city,
            "hooks": hooks, "origin": "backfill", "extra": {"date_bound": bool(spec.get("date_bound"))}}


def find_or_create_idea(db: WMVDB, spec: dict, city: str) -> int:
    """The idea for a carousel id (external key `carousel:<id>`, or the series-map placeholder `carousel:<NN>`)."""
    cid = spec["id"]
    for key in (f"carousel:{cid}", f"carousel:{cid.split('-')[0]}"):
        found = ideas_store.find_by_key(db, key)
        if found is not None:
            if key != f"carousel:{cid}":
                ideas_store.update_idea(db, found, {"external_key": f"carousel:{cid}"})
            return found
    return ideas_store.create_idea(db, str(spec.get("title") or cid), external_key=f"carousel:{cid}",
                                   **_idea_fields(spec, city))


def upsert_spec(db: WMVDB, cid: str, city: str, spec: dict) -> dict:
    """Store a spec as the carousel script for (id, city), creating the idea and script when missing. An unchanged spec
    changes nothing; a changed one becomes a new version (in_review) and flags the pieces made from the old text."""
    spec = {**spec, "id": cid, "city": city}
    report = carousel_spec.report(spec, city)
    ref = script_ref(db, cid, city)
    if ref is not None:
        row = db.conn.execute("SELECT draft_json FROM scripts WHERE id=?", (ref["script_id"],)).fetchone()
        if _loads(row["draft_json"]) == spec:
            return {**ref, "created": False, "changed": False}
        store.add_script_version(db, ref["script_id"], spec, report, None, status="in_review")
        ideas_store.mark_outputs_stale(db, ref["script_id"])
        return {**ref, "status": "in_review", "created": False, "changed": True}
    idea_id = find_or_create_idea(db, spec, city)
    script_id = store.create_script(db, "idea", idea_id=idea_id, city=city, created_via="backfill", kind="carousel",
                                    label=SCRIPT_LABEL)
    store.add_script_version(db, script_id, spec, report, None, status="in_review")
    ideas_store.refresh_stage(db, idea_id)
    return {"script_id": script_id, "idea_id": idea_id, "status": "in_review", "label": SCRIPT_LABEL, "created": True,
            "changed": True}
