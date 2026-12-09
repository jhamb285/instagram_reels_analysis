"""Carousel studio: carousel scripts (content) and designs kept apart, so any script can be shown in any design.

- Scripts come from the spec JSON files the kit keeps (uploaded to <WMV_LIBRARY_DIR>/carousel-specs/<id>.<city>.json);
  a carousel with no spec falls back to the data in its rendered meta.json.
- Designs come from <WMV_LIBRARY_DIR>/carousel-designs.json; styles seen in rendered folders are added when unlisted.
- A "pair" is (script id, city, design). Its render state is read from the rendered folders in library.carousels().
- Render requests are a small queue (table carousel_render_requests): the page queues one, the Mac worker
  (scripts/carousel_render_worker.py) claims it, renders, uploads the style folder and marks it done or failed.
- Uploads are treated as hostile: strict names, size caps, no extraction of paths, staged then moved into place.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tarfile
import threading
import time
import uuid
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any

from . import config, library
from .db import WMVDB

SPECS_DIRNAME = "carousel-specs"
DESIGNS_FILENAME = "carousel-designs.json"
INCOMING_DIRNAME = ".incoming"

SCRIPT_ID_RE = re.compile(r"^[a-z][0-9]{2}-[a-z0-9-]{1,60}$")
DESIGN_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
CITIES = ("dubai", "bangalore")
MOTIONS = library.CAROUSEL_MOTIONS  # none | cover | all
SPEC_FILE_RE = re.compile(r"^([a-z][0-9]{2}-[a-z0-9-]{1,60})\.(dubai|bangalore)\.json$")
UPLOAD_NAME_RE = re.compile(r"^(\d{2}|cover-[abcm])\.(jpg|mp4)$")

MAX_JPG_BYTES = 6 * 1024 * 1024
MAX_MP4_BYTES = 12 * 1024 * 1024
MAX_UPLOAD_BYTES = 120 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 200
MAX_SLIDE_NUMBER = 30
MAX_META_BYTES = 256 * 1024
MAX_SPEC_BYTES = 512 * 1024
MAX_DESIGNS_BYTES = 128 * 1024
CHUNK_SIZE = 512 * 1024  # chunked upload: every request body stays far below a 1 MB proxy limit
MAX_START_BODY = MAX_META_BYTES + 4 * 1024
SESSION_MAX_AGE = 30 * 60
MAX_SESSIONS = 6
UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")
SESSIONS_DIRNAME = "carousel-uploads"
STALE_CLAIM_SECONDS = 20 * 60
MAX_ACTIVE_REQUESTS = 100
ERROR_MAX_CHARS = 2000
_COPY_CHUNK = 256 * 1024

_lock = threading.Lock()  # one upload or catalogue write at a time (single process)
_spec_cache: dict = {"key": None, "at": 0.0, "value": None}

# Display names and groups for designs the catalogue file does not describe (it wins when it does).
DEFAULT_NAMES = {
    "type-led": "Type-led", "big-number": "Big number", "story-frame": "Story frame", "map": "Map", "chat": "Chat",
    "event-cards": "Event cards", "cream": "Cream", "marker": "Marker", "glass-night": "Glass Night",
    "lock-screen": "Lock Screen", "lock-screen-motion": "Lock Screen · motion", "marker-notes": "Marker Notes",
    "venue-bleed": "Venue Bleed", "polaroid-wall": "Polaroid Wall", "specimen": "Specimen",
    "cream-editorial": "Cream Editorial", "night-flyer": "Night Flyer", "nano-original": "Nano Original",
    "midnight-glass": "Midnight Glass", "neon-radar": "Neon Radar",
}
SITE_LOOK = ("type-led", "big-number", "story-frame", "map", "chat", "event-cards", "cream", "marker")
OFF_BRAND = ("nano-original", "midnight-glass")
GROUP_ORDER = ("Site look", "Off-brand", "Pilot themes", "Other")


class StudioError(ValueError):
    """A request the studio refuses. `status` is the HTTP code the route should answer with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ── Files ──

def specs_dir() -> Path:
    return config.WMV_LIBRARY_DIR / SPECS_DIRNAME


def designs_file() -> Path:
    return config.WMV_LIBRARY_DIR / DESIGNS_FILENAME


def clear_caches() -> None:
    _spec_cache.update(key=None, at=0.0, value=None)
    library.clear_carousel_cache()


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _load_specs(db: WMVDB | None = None) -> dict[str, dict[str, dict]]:
    """{script id: {city: spec}}: the database's carousel scripts first (when `db` is given), then carousel-specs/ files
    for whatever the database does not hold."""
    found = {cid: dict(cities) for cid, cities in _file_specs().items()}
    if db is not None:
        from . import carousel_sync

        for cid, cities in carousel_sync.specs_from_db(db).items():
            found.setdefault(cid, {}).update(cities)
    return found


def _file_specs() -> dict[str, dict[str, dict]]:
    """{script id: {city: spec}} from carousel-specs/. Re-read at most every CAROUSEL_SCAN_TTL seconds."""
    base = specs_dir()
    now = time.monotonic()
    if _spec_cache["key"] == str(base) and now - _spec_cache["at"] < library.CAROUSEL_SCAN_TTL:
        return _spec_cache["value"]
    found: dict[str, dict[str, dict]] = {}
    for path in sorted(base.glob("*.json")) if base.is_dir() else []:
        match = SPEC_FILE_RE.match(path.name)
        if not match or path.is_symlink():
            continue
        try:
            spec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(spec, dict) and isinstance(spec.get("slides"), list):
            found.setdefault(match.group(1), {})[match.group(2)] = spec
    _spec_cache.update(key=str(base), at=now, value=found)
    return found


# ── Scripts ──

def _text(value: Any, limit: int = 400) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _first_text(slide: dict, keys: tuple[str, ...]) -> str:
    return next((t for t in (_text(slide.get(k)) for k in keys) if t), "")


def _slide_details(slide: dict) -> list[str]:
    """The short supporting lines of a slide (poll options, list items, the ask…), for the text outline."""
    out: list[str] = []
    for opt in slide.get("options") or []:
        if isinstance(opt, dict):
            out.append(f"{_text(opt.get('key'), 4)} {_text(opt.get('text'), 80)}".strip())
    for item in slide.get("items") or []:
        if isinstance(item, dict):
            out.append(" · ".join(t for t in (_text(item.get("title"), 80), _text(item.get("meta"), 80)) if t))
        elif isinstance(item, str):
            out.append(_text(item, 120))
    for side in ("left", "right"):
        part = slide.get(side)
        if isinstance(part, dict):
            out.append(" · ".join(t for t in (_text(part.get("label"), 60), _text(part.get("value"), 60), _text(part.get("note"), 80)) if t))
    for msg in slide.get("messages") or []:
        if isinstance(msg, dict) and _text(msg.get("text")):
            out.append(f"{_text(msg.get('from'), 20)}: {_text(msg.get('text'), 120)}")
    for area in slide.get("areas") or []:
        if isinstance(area, dict):
            out.append(" · ".join(t for t in (_text(area.get("name"), 60), _text(area.get("note"), 80)) if t))
    for ev in slide.get("events") or []:
        if isinstance(ev, dict):
            out.append(" · ".join(t for t in (_text(ev.get("title"), 80), _text(ev.get("venue"), 60)) if t))
    ask = slide.get("ask")
    if isinstance(ask, dict) and _text(ask.get("text")):
        out.append(f"Ask ({_text(ask.get('type'), 12)}): {_text(ask.get('text'), 120)}")
    return [d for d in out if d][:10]


def _slide_outline(n: int, slide: Any) -> dict:
    if not isinstance(slide, dict):
        return {"n": n, "layout": "", "headline": "", "body": "", "details": []}
    layout = _text(slide.get("layout"), 20)
    headline = _first_text(slide, ("headline", "question", "payoff", "myth", "kicker"))
    if layout == "stat":
        headline = " ".join(t for t in (_text(slide.get("kicker"), 40), _text(slide.get("value"), 80)) if t)
    if layout == "cover":
        headline = "Cover: the chosen hook goes here"
    body = _first_text(slide, ("body", "fact", "label"))
    return {"n": n, "layout": layout, "headline": headline, "body": body, "details": _slide_details(slide)}


def _hooks(raw: Any) -> list[dict]:
    return [{"id": _text(h.get("id"), 2), "type": _text(h.get("type"), 40), "cover": _text(h.get("cover")),
             "sub": _text(h.get("sub")) or None} for h in raw if isinstance(h, dict)] if isinstance(raw, list) else []


def _city_payload(spec: dict | None, rendered: dict | None) -> dict:
    """One city of a script. Outline from the spec (else one line per alt text); hooks, caption, hashtags and
    alt prefer the rendered meta (fact tokens already filled in) over the spec's raw tokens."""
    spec, rendered = spec or {}, rendered or {}
    use = rendered if rendered.get("hooks") else spec
    slides = spec.get("slides")
    alt = [str(a)[:300] for a in (use.get("alt") or [])] if isinstance(use.get("alt"), list) else []
    if isinstance(slides, list):
        outline = [_slide_outline(i, s) for i, s in enumerate(slides, 1)]
    else:
        outline = [{"n": i, "layout": "", "headline": a, "body": "", "details": []} for i, a in enumerate(alt, 1)]
    count = len(outline) or (rendered.get("slide_count") if isinstance(rendered.get("slide_count"), int) else 0)
    tags = use.get("hashtags")
    return {"source": "spec" if spec else "meta", "resolved": use is rendered, "slide_count": count,
            "hooks": _hooks(use.get("hooks")), "outline": outline, "alt": alt,
            "caption": _text(use.get("caption"), 4000),
            "hashtags": [str(t).lstrip("#")[:60] for t in tags] if isinstance(tags, list) else []}


def _script_head(cid: str, specs: dict[str, dict], entry: dict | None) -> dict:
    first = next(iter(specs.values()), {})
    src = {**(entry or {}), **{k: v for k, v in first.items() if v not in (None, "")}}
    return {"id": cid, "title": _text(src.get("title"), 120) or cid, "series": str(src.get("series") or cid[:1]).upper()[:2],
            "shape": _text(src.get("shape"), 40), "mechanic": _text(src.get("mechanic"), 40),
            "angle": _text(src.get("angle"), 12), "pillar": _text(first.get("pillar"), 60),
            "persona": _text(first.get("persona"), 60), "date_bound": bool(src.get("date_bound"))}


def scripts(db: WMVDB | None = None) -> dict[str, dict]:
    """Every script by id: database scripts and spec files, then rendered carousels that have no spec (or lack a city)."""
    specs, rendered = _load_specs(db), library.carousels()
    out: dict[str, dict] = {}
    for cid in sorted(set(specs) | set(rendered)):
        spec_cities, meta_cities = specs.get(cid, {}), (rendered.get(cid) or {}).get("cities", {})
        cities = {c: _city_payload(spec_cities.get(c), meta_cities.get(c)) for c in CITIES
                  if c in spec_cities or c in meta_cities}
        if not cities:
            continue
        out[cid] = {**_script_head(cid, spec_cities, rendered.get(cid)), "cities": cities}
    return out


def script_summary(script: dict) -> dict:
    return {k: script[k] for k in ("id", "title", "series", "shape", "mechanic", "angle", "date_bound")} | {
        "cities": list(script["cities"]), "hooks": {c: [h["cover"] for h in v["hooks"]] for c, v in script["cities"].items()}}


def list_scripts(city: str | None = None, db: WMVDB | None = None) -> dict:
    items = [script_summary(s) for s in scripts(db).values() if not city or city in s["cities"]]
    names = {s["code"]: s["name"] for s in library.carousel_series()}
    order = {code: i for i, code in enumerate(names)}
    items.sort(key=lambda s: (order.get(s["series"], 999), s["id"]))
    return {"scripts": items, "series": [{"code": c, "name": n} for c, n in names.items()]}


def get_script(cid: str, db: WMVDB | None = None) -> dict | None:
    return scripts(db).get(cid)


def get_spec(cid: str, city: str, db: WMVDB | None = None) -> dict | None:
    """The spec the Mac should render for (id, city): the database's, else the uploaded file's."""
    if not (SCRIPT_ID_RE.match(cid) and city in CITIES):
        return None
    return _load_specs(db).get(cid, {}).get(city)


# ── Designs ──

def _clean_design(raw: Any) -> dict | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("slug"), str) or not DESIGN_RE.match(raw["slug"]):
        return None
    slug = raw["slug"]
    motions = [m for m in MOTIONS if isinstance(raw.get("motion"), list) and m in raw["motion"]] or list(MOTIONS)
    return {"slug": slug, "name": _text(raw.get("name"), 60) or DEFAULT_NAMES.get(slug) or slug.replace("-", " ").title(),
            "description": _text(raw.get("description"), 240), "group": _text(raw.get("group"), 40) or _default_group(slug),
            "motion": motions}


def _default_group(slug: str) -> str:
    return "Site look" if slug in SITE_LOOK else "Off-brand" if slug in OFF_BRAND else "Pilot themes"


def _catalogue() -> list[dict]:
    try:
        raw = json.loads(designs_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    raw = raw.get("designs") if isinstance(raw, dict) else raw
    seen, out = set(), []
    for item in raw if isinstance(raw, list) else []:
        design = _clean_design(item)
        if design and design["slug"] not in seen:
            seen.add(design["slug"])
            out.append(design)
    return out


def _motion_levels(files: set[str], slide_names: list[str]) -> list[str]:
    """none (the stills), cover (every cover has an MP4), all (and every other slide has one), from the MP4s present."""
    covers = [h for h in "abc" if f"cover-{h}.jpg" in files]
    cover_ok = bool(covers) and all(f"cover-{h}.mp4" in files for h in covers)
    levels = ["none"] if slide_names else []
    if levels and cover_ok:
        levels.append("cover")
        if all(n.replace(".jpg", ".mp4") in files for n in slide_names if n != "01.jpg"):
            levels.append("all")
    return levels


def _url_name(url: str) -> str:
    return url.split("?")[0].rsplit("/", 1)[-1]


def _style_files(city_data: dict, design: str) -> set[str]:
    names = {_url_name(u) for u in city_data["slides"].get(design, [])}
    names |= {_url_name(u) for u in city_data["covers"].get(design, {}).values()}
    names |= {_url_name(u) for u in city_data["motion"].get(design, {}).values()}
    return names


def rendered_pairs() -> list[dict]:
    """Every (script, city, design) with rendered slides, and the motion levels it has."""
    out = []
    for cid, entry in library.carousels().items():
        for city, data in entry["cities"].items():
            for design in data["styles"]:
                files = _style_files(data, design)
                names = [_url_name(u) for u in data["slides"][design]]
                out.append({"script_id": cid, "city": city, "design": design, "levels": _motion_levels(files, names)})
    return out


def _samples(pairs: list[dict]) -> dict[str, dict]:
    """A sample cover URL per design: the first rendered carousel in that design (Dubai first, cover A first)."""
    carousels = library.carousels()
    out: dict[str, dict] = {}
    rank = {c: i for i, c in enumerate(CITIES)}
    for pair in sorted(pairs, key=lambda p: (rank.get(p["city"], 9), p["script_id"])):
        covers = carousels[pair["script_id"]]["cities"][pair["city"]]["covers"].get(pair["design"], {})
        url = covers.get("a") or next(iter(covers.values()), None)
        if url and pair["design"] not in out:
            out[pair["design"]] = {"thumb": url, "sample": pair["script_id"]}
    return out


def designs() -> list[dict]:
    """The catalogue (when uploaded) plus any rendered style it does not list, each with a sample thumbnail."""
    pairs = rendered_pairs()
    listed = {d["slug"]: d for d in _catalogue()}
    for slug in sorted({p["design"] for p in pairs} - set(listed)):
        listed[slug] = _clean_design({"slug": slug})  # type: ignore[assignment]
    samples = _samples(pairs)
    count = {slug: sum(1 for p in pairs if p["design"] == slug) for slug in listed}
    out = [{**d, "thumb": (samples.get(slug) or {}).get("thumb"), "rendered": count[slug]} for slug, d in listed.items()]
    order = {g: i for i, g in enumerate(GROUP_ORDER)}
    return sorted(out, key=lambda d: (order.get(d["group"], 98), d["group"]))


def design_groups(items: list[dict]) -> list[str]:
    return list(dict.fromkeys(d["group"] for d in items))


def save_designs(raw: Any) -> list[dict]:
    """Replace the catalogue with the valid entries of `raw` (a list or {"designs": [...]})."""
    items = raw.get("designs") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise StudioError("Send a list of designs or {\"designs\": [...]}")
    cleaned = [d for d in (_clean_design(i) for i in items) if d]
    if len(cleaned) != len(items):
        raise StudioError("Every design needs a slug of lowercase letters, digits and hyphens")
    with _lock:
        _write_json_atomic(designs_file(), {"designs": cleaned})
    return cleaned


def save_spec(cid: str, city: str, spec: Any, db: WMVDB | None = None) -> dict | None:
    """Keep a spec: as a file (the fallback the studio still reads) and, with `db`, as the carousel script of its idea
    (created when missing). Returns the script reference when the database was written."""
    if not SCRIPT_ID_RE.match(cid) or city not in CITIES:
        raise StudioError("Bad script id or city")
    if not isinstance(spec, dict) or not isinstance(spec.get("slides"), list) or not isinstance(spec.get("hooks"), list):
        raise StudioError("A spec needs slides and hooks lists")
    if spec.get("id", cid) != cid or spec.get("city", city) != city:
        raise StudioError("The spec's id and city must match the URL")
    with _lock:
        _write_json_atomic(specs_dir() / f"{cid}.{city}.json", spec)
    clear_caches()
    if db is None:
        return None
    from . import carousel_sync

    return carousel_sync.upsert_spec(db, cid, city, spec)


# ── Pair state ──

def pair_state(cid: str, city: str, design: str, db: WMVDB | None = None) -> dict:
    """What exists for one (script, city, design): files, motion levels, URLs, and the latest render request."""
    if not (SCRIPT_ID_RE.match(cid) and city in CITIES and DESIGN_RE.match(design)):
        raise StudioError("Bad script id, city or design", 404)
    script = get_script(cid, db)
    if script is None or city not in script["cities"]:
        raise StudioError("No such script in this city", 404)
    data = ((library.carousels().get(cid) or {}).get("cities") or {}).get(city)
    rendered = bool(data) and design in data["styles"]
    out: dict[str, Any] = {"script_id": cid, "city": city, "design": design, "rendered": rendered,
                           "levels": [], "files": [], "slides": [], "covers": {}, "motion": {}, "motion_hooks": {},
                           "latest_request": latest_request(db, cid, city, design) if db is not None else None}
    if not rendered:
        return out
    files = _style_files(data, design)
    names = [_url_name(u) for u in data["slides"][design]]
    out.update(files=sorted(files), levels=_motion_levels(files, names), slides=data["slides"][design],
               covers=data["covers"].get(design, {}), motion=data["motion"].get(design, {}),
               motion_hooks=data["motion_hooks"].get(design, {}))
    return out


# ── Render requests ──

_SCHEMA = """
CREATE TABLE IF NOT EXISTS carousel_render_requests (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    script_id    TEXT NOT NULL,
    city         TEXT NOT NULL,
    design       TEXT NOT NULL,
    motion       TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'queued',
    error        TEXT,
    worker       TEXT,
    requested_at REAL NOT NULL,
    started_at   REAL,
    finished_at  REAL
);
CREATE INDEX IF NOT EXISTS idx_carousel_render_status ON carousel_render_requests(status, id);
"""
_COLUMNS = "id, script_id, city, design, motion, status, error, requested_at, started_at, finished_at"


def ensure_schema(db: WMVDB) -> None:
    db.conn.executescript(_SCHEMA)


def _request_row(row: Any) -> dict:
    return {k: row[k] for k in row.keys() if k != "worker"}


def get_request(db: WMVDB, request_id: int) -> dict | None:
    ensure_schema(db)
    row = db.conn.execute(f"SELECT {_COLUMNS} FROM carousel_render_requests WHERE id=?", (request_id,)).fetchone()
    return _request_row(row) if row else None


def latest_request(db: WMVDB, cid: str, city: str, design: str) -> dict | None:
    ensure_schema(db)
    row = db.conn.execute(f"SELECT {_COLUMNS} FROM carousel_render_requests WHERE script_id=? AND city=? AND design=? "
                          "ORDER BY id DESC LIMIT 1", (cid, city, design)).fetchone()
    return _request_row(row) if row else None


def list_requests(db: WMVDB, status: str | None = None, limit: int = 50) -> list[dict]:
    ensure_schema(db)
    where, args = ("WHERE status=?", [status]) if status else ("", [])
    rows = db.conn.execute(f"SELECT {_COLUMNS} FROM carousel_render_requests {where} ORDER BY id DESC LIMIT ?",
                           (*args, max(1, min(limit, 200)))).fetchall()
    return [_request_row(r) for r in rows]


def create_request(db: WMVDB, cid: str, city: str, design: str, motion: str) -> tuple[dict, bool]:
    """Queue a render. Returns (request, created); an identical queued or rendering request is returned as it is."""
    if motion not in MOTIONS:
        raise StudioError(f"Motion must be one of {list(MOTIONS)}", 422)
    script = get_script(cid, db) if SCRIPT_ID_RE.match(cid) else None
    if script is None or city not in script["cities"]:
        raise StudioError("No such script in this city", 404)
    known = {d["slug"]: d for d in designs()}
    if design not in known:
        raise StudioError("No such design", 404)
    if motion not in known[design]["motion"]:
        raise StudioError(f"{known[design]['name']} does not support motion '{motion}'", 422)
    ensure_schema(db)
    active = db.conn.execute("SELECT id FROM carousel_render_requests WHERE script_id=? AND city=? AND design=? "
                             "AND motion=? AND status IN ('queued','rendering') ORDER BY id LIMIT 1",
                             (cid, city, design, motion)).fetchone()
    if active:
        return get_request(db, active["id"]) or {}, False
    if db.conn.execute("SELECT COUNT(*) FROM carousel_render_requests WHERE status IN ('queued','rendering')").fetchone()[0] >= MAX_ACTIVE_REQUESTS:
        raise StudioError("The render queue is full; wait for the Mac to catch up", 429)
    cur = db.conn.execute("INSERT INTO carousel_render_requests(script_id, city, design, motion, requested_at) "
                          "VALUES(?,?,?,?,?)", (cid, city, design, motion, time.time()))
    db.conn.commit()
    return get_request(db, int(cur.lastrowid)) or {}, True


def claim_next(db: WMVDB, worker: str, now: float | None = None) -> dict | None:
    """Oldest queued request, marked rendering. A claim older than STALE_CLAIM_SECONDS goes back to queued first."""
    ensure_schema(db)
    now = time.time() if now is None else now
    db.conn.execute("UPDATE carousel_render_requests SET status='queued', started_at=NULL, worker=NULL "
                    "WHERE status='rendering' AND started_at < ?", (now - STALE_CLAIM_SECONDS,))
    db.conn.commit()
    for _ in range(3):  # another claimer may win the row between select and update
        row = db.conn.execute("SELECT id FROM carousel_render_requests WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return None
        cur = db.conn.execute("UPDATE carousel_render_requests SET status='rendering', started_at=?, worker=?, error=NULL "
                              "WHERE id=? AND status='queued'", (now, worker[:100], row["id"]))
        db.conn.commit()
        if cur.rowcount:
            return get_request(db, row["id"])
    return None


def _finish(db: WMVDB, request_id: int, status: str, error: str | None, now: float | None) -> dict:
    ensure_schema(db)
    cur = db.conn.execute("UPDATE carousel_render_requests SET status=?, error=?, finished_at=? "
                          "WHERE id=? AND status='rendering'",
                          (status, (error or "")[:ERROR_MAX_CHARS] or None, time.time() if now is None else now, request_id))
    db.conn.commit()
    if not cur.rowcount:
        raise StudioError("Request is not being rendered (unknown, finished, or its claim expired)", 409)
    clear_caches()
    return get_request(db, request_id) or {}


def complete_request(db: WMVDB, request_id: int, now: float | None = None) -> dict:
    """Mark a render done and record the piece against its idea (clearing "script changed since render")."""
    request = _finish(db, request_id, "done", None, now)
    record_output(db, request)
    return request


def record_output(db: WMVDB, request: dict) -> dict | None:
    """idea_outputs row for a finished render. A carousel that only exists as a spec file has no idea, so nothing is written."""
    from . import carousel_sync, ideas_store

    ref = carousel_sync.script_ref(db, request["script_id"], request["city"])
    if ref is None or not ref["idea_id"]:
        return None
    return ideas_store.add_output(db, int(ref["idea_id"]), "carousel", request["script_id"], request["city"],
                                  request["design"], request["motion"], int(ref["script_id"]))


def fail_request(db: WMVDB, request_id: int, error: str, now: float | None = None) -> dict:
    return _finish(db, request_id, "failed", error or "render failed", now)


# ── Uploads ──

def _check_pair(cid: str, city: str, design: str) -> None:
    if not SCRIPT_ID_RE.match(cid):
        raise StudioError("Bad script id")
    if city not in CITIES:
        raise StudioError("City must be dubai or bangalore")
    if not DESIGN_RE.match(design):
        raise StudioError("Bad design slug")


def _clean_member_name(raw: str, design: str) -> str:
    """The file name of an archive member, or StudioError. Only `NN.jpg|mp4` and `cover-[abcm].jpg|mp4`, flat or
    under one `<design>/` folder."""
    name = raw
    if "\\" in name or "\x00" in name or name.startswith("/"):
        raise StudioError(f"Bad name in the archive: {raw!r}")
    for prefix in ("./", f"{design}/", f"./{design}/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    if not UPLOAD_NAME_RE.match(name):
        raise StudioError(f"File not allowed in the archive: {raw!r}")
    if name.endswith(("jpg", "mp4")) and name[:2].isdigit() and not 1 <= int(name[:2]) <= MAX_SLIDE_NUMBER:
        raise StudioError(f"Slide number out of range: {name}")
    return name


def _copy_capped(src: IO[bytes], dest: Path, cap: int) -> int:
    size = 0
    with dest.open("wb") as out:
        while chunk := src.read(_COPY_CHUNK):
            size += len(chunk)
            if size > cap:
                raise StudioError(f"{dest.name} is over the {cap // (1024 * 1024)} MB limit", 413)
            out.write(chunk)
    return size


def _cap_for(name: str) -> int:
    return MAX_JPG_BYTES if name.endswith(".jpg") else MAX_MP4_BYTES


class _Budget:
    """Counts files and bytes across one upload."""

    def __init__(self) -> None:
        self.names: set[str] = set()
        self.total = 0

    def add(self, name: str) -> None:
        if name in self.names:
            raise StudioError(f"Duplicate file in the archive: {name}")
        self.names.add(name)

    def spend(self, size: int) -> None:
        self.total += size
        if self.total > MAX_UPLOAD_BYTES:
            raise StudioError("The upload is over 120 MB", 413)


def _extract_zip(fileobj: IO[bytes], dest: Path, design: str, budget: _Budget) -> None:
    with zipfile.ZipFile(fileobj) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_MEMBERS:
            raise StudioError("Too many files in the archive")
        for info in infos:
            if info.is_dir() and info.filename.strip("/") in ("", design, "."):
                continue
            if info.is_dir() or (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise StudioError(f"Folders and links are not allowed: {info.filename!r}")
            name = _clean_member_name(info.filename, design)
            if info.file_size > _cap_for(name):
                raise StudioError(f"{name} is over the size limit", 413)
            budget.add(name)
            with zf.open(info) as src:
                budget.spend(_copy_capped(src, dest / name, _cap_for(name)))


def _extract_tar(fileobj: IO[bytes], dest: Path, design: str, budget: _Budget) -> None:
    with tarfile.open(fileobj=fileobj, mode="r:*") as tf:
        for count, member in enumerate(tf, 1):
            if count > MAX_ARCHIVE_MEMBERS:
                raise StudioError("Too many files in the archive")
            if member.isdir() and member.name.strip("/") in ("", ".", design):
                continue
            if not member.isreg():
                raise StudioError(f"Only plain files are allowed: {member.name!r}")
            name = _clean_member_name(member.name, design)
            if member.size > _cap_for(name):
                raise StudioError(f"{name} is over the size limit", 413)
            budget.add(name)
            src = tf.extractfile(member)
            if src is None:
                raise StudioError(f"Cannot read {member.name!r}")
            budget.spend(_copy_capped(src, dest / name, _cap_for(name)))


def _extract(fileobj: IO[bytes], dest: Path, design: str) -> set[str]:
    fileobj.seek(0)
    budget = _Budget()
    try:
        if zipfile.is_zipfile(fileobj):
            fileobj.seek(0)
            _extract_zip(fileobj, dest, design, budget)
        else:
            fileobj.seek(0)
            _extract_tar(fileobj, dest, design, budget)
    except (zipfile.BadZipFile, tarfile.TarError, EOFError, zlib.error, RuntimeError, NotImplementedError) as e:
        raise StudioError("The archive is not a readable zip or tar") from e
    return budget.names


def _check_contents(dest: Path, names: set[str]) -> None:
    """01.jpg and contiguous slide numbers; real JPEG and MP4 headers; every MP4 has its JPG poster."""
    numbered = sorted(n for n in names if n[:2].isdigit() and n.endswith(".jpg"))
    if numbered != [f"{i:02d}.jpg" for i in range(1, len(numbered) + 1)] or not numbered:
        raise StudioError("The archive needs 01.jpg, 02.jpg … with no gaps")
    for name in sorted(names):
        head = (dest / name).read_bytes()[:12]
        if name.endswith(".jpg") and head[:3] != b"\xff\xd8\xff":
            raise StudioError(f"{name} is not a JPEG")
        if name.endswith(".mp4"):
            if head[4:8] != b"ftyp":
                raise StudioError(f"{name} is not an MP4")
            if name[:-4] + ".jpg" not in names:
                raise StudioError(f"{name} needs {name[:-4]}.jpg beside it as its poster")


_META_STR = ("title", "shape", "mechanic", "angle", "pillar", "persona", "caption")
_META_LIST = ("hooks", "hashtags", "alt", "facts_used", "media", "spec_styles")
_META_DICT = ("slide_counts", "motion_hooks")


def _clean_meta(raw: bytes, cid: str, city: str) -> dict:
    """The fields of an uploaded meta.json the server keeps. Everything else is dropped."""
    if len(raw) > MAX_META_BYTES:
        raise StudioError("meta.json is over 256 KB", 413)
    try:
        meta = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise StudioError("meta.json is not valid JSON") from e
    if not isinstance(meta, dict):
        raise StudioError("meta.json must be an object")
    if meta.get("id", cid) != cid or meta.get("city", city) != city:
        raise StudioError("meta.json id and city do not match the upload")
    out: dict[str, Any] = {k: meta[k] for k in _META_STR if isinstance(meta.get(k), str)}
    out.update({k: meta[k] for k in _META_LIST if isinstance(meta.get(k), list)})
    out.update({k: meta[k] for k in _META_DICT if isinstance(meta.get(k), dict)})
    if isinstance(meta.get("date_bound"), bool):
        out["date_bound"] = meta["date_bound"]
    if isinstance(meta.get("slides"), int) and not isinstance(meta["slides"], bool):
        out["slides"] = meta["slides"]
    if isinstance(meta.get("series"), str) and re.fullmatch(r"[A-Za-z]", meta["series"]):
        out["series"] = meta["series"].upper()
    return out


def _merge_meta(existing: dict | None, new: dict, design: str, cid: str, city: str, has_motion_cover: bool) -> dict:
    """The stored meta with `design` added to its styles. Other styles and their per-style data stay as they were."""
    merged = dict(existing or {})
    per_style = {key: dict(merged[key]) if isinstance(merged.get(key), dict) else {} for key in _META_DICT}
    merged.update({k: v for k, v in new.items() if k not in _META_DICT})
    for key in _META_DICT:
        if isinstance(new.get(key), dict) and design in new[key]:
            per_style[key][design] = new[key][design]
    if not has_motion_cover:
        per_style["motion_hooks"].pop(design, None)
    for key, value in per_style.items():
        merged[key] = value
        if not value:
            merged.pop(key)
    styles = [s for s in (existing or {}).get("styles", []) if isinstance(s, str)]
    merged["styles"] = styles + ([design] if design not in styles else [])
    merged.update(id=cid, city=city, rendered_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    merged.pop("errors", None)
    return merged


def _swap_into_place(staged: Path, target: Path, trash: Path) -> None:
    if target.is_symlink():
        raise StudioError("The target folder is a link; refusing to replace it", 409)
    moved = False
    if target.exists():
        os.replace(target, trash)
        moved = True
    try:
        os.replace(staged, target)
    except OSError:
        if moved:
            os.replace(trash, target)
        raise
    if moved:
        shutil.rmtree(trash, ignore_errors=True)


def _read_existing_meta(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def store_upload(cid: str, city: str, design: str, archive: IO[bytes], meta_raw: bytes) -> dict:
    """Validate and install one style folder for (cid, city, design), merging the style into meta.json."""
    _check_pair(cid, city, design)
    meta = _clean_meta(meta_raw, cid, city)
    root = library.carousels_dir()
    stage = root / INCOMING_DIRNAME / uuid.uuid4().hex
    folder = stage / design
    try:
        folder.mkdir(parents=True)
        names = _extract(archive, folder, design)
        _check_contents(folder, names)
        total = sum((folder / n).stat().st_size for n in names)
        with _lock:
            city_dir = root / cid / city
            if not city_dir.resolve().is_relative_to(root.resolve()):
                raise StudioError("Bad target", 409)
            city_dir.mkdir(parents=True, exist_ok=True)
            _swap_into_place(folder, city_dir / design, stage / "old")
            merged = _merge_meta(_read_existing_meta(city_dir / "meta.json"), meta, design, cid, city, "cover-m.mp4" in names)
            _write_json_atomic(city_dir / "meta.json", merged)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    clear_caches()
    return {"script_id": cid, "city": city, "design": design, "files": len(names), "bytes": total,
            "styles": merged["styles"]}


# ── Matrix helper for the page ──

def matrix(city: str, db: WMVDB | None = None) -> dict:
    """Rendered pairs of one city: {script_id: {design: [levels]}}. With `db`, database scripts of that city that
    have no render yet are listed too (an empty row)."""
    rows: dict[str, dict[str, list[str]]] = {}
    if db is not None:
        from . import carousel_sync

        for cid, cities in carousel_sync.specs_from_db(db).items():
            if city in cities:
                rows[cid] = {}
    for pair in rendered_pairs():
        if pair["city"] == city:
            rows.setdefault(pair["script_id"], {})[pair["design"]] = pair["levels"]
    return {"city": city, "rows": rows}


def for_idea(db: WMVDB, idea_id: int) -> dict:
    """Everything the idea page's Create-content panel needs: the idea's carousel scripts per city, the designs,
    the rendered pairs (with motion levels and the stale flag) and the latest render requests."""
    from . import carousel_sync

    carousel_sync.ensure_idea_ids(db, idea_id)
    rows = db.conn.execute("SELECT id, city, label, status, draft_json, updated_at FROM scripts WHERE idea_id=? "
                           "AND kind='carousel' AND status != 'rejected' ORDER BY id", (idea_id,)).fetchall()
    per_city: dict[str, list[dict]] = {c: [] for c in CITIES}
    for row in rows:
        spec = json.loads(row["draft_json"] or "{}")
        if row["city"] in per_city and isinstance(spec.get("slides"), list):
            per_city[row["city"]].append({
                "script_id": row["id"], "studio_id": spec.get("id"), "label": row["label"], "status": row["status"],
                "title": spec.get("title", ""), "slides": len(spec["slides"]), "updated_at": row["updated_at"]})
    studio_ids = {s["studio_id"] for items in per_city.values() for s in items}
    stale = {(o["key"], o["city"], o["design"]): bool(o["stale"]) for o in _idea_outputs(db, idea_id)}
    pairs = [{**p, "stale": stale.get((p["script_id"], p["city"], p["design"]), False)}
             for p in rendered_pairs() if p["script_id"] in studio_ids]
    items = designs()
    ensure_schema(db)
    marks = ",".join("?" * len(studio_ids)) or "NULL"
    requests = db.conn.execute(f"SELECT {_COLUMNS} FROM carousel_render_requests WHERE script_id IN ({marks}) "
                               "ORDER BY id DESC LIMIT 20", list(studio_ids)).fetchall()
    return {"idea_id": idea_id, "scripts": per_city, "designs": items, "groups": design_groups(items),
            "rendered": pairs, "requests": [_request_row(r) for r in requests]}


def _idea_outputs(db: WMVDB, idea_id: int) -> list[dict]:
    from . import ideas_store

    return [o for o in ideas_store.list_outputs(db, idea_id) if o["kind"] == "carousel"]



# ── Chunked upload (for proxies that cap the request body): start, PUT chunks in order, finish ──

def sessions_dir() -> Path:
    return config.WMV_LIBRARY_DIR / SESSIONS_DIRNAME


def _session_dir(upload_id: str) -> Path:
    """The folder of one session. The id is checked against a pattern first, so nothing else reaches the path."""
    if not UPLOAD_ID_RE.match(upload_id):
        raise StudioError("No such upload", 404)
    return sessions_dir() / upload_id


def _read_session(upload_id: str) -> dict:
    try:
        return json.loads((_session_dir(upload_id) / "session.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise StudioError("No such upload (it may have expired)", 404) from None


def _write_session(upload_id: str, info: dict) -> None:
    _write_json_atomic(_session_dir(upload_id) / "session.json", info)


def drop_session(upload_id: str) -> None:
    if UPLOAD_ID_RE.match(upload_id):
        shutil.rmtree(sessions_dir() / upload_id, ignore_errors=True)


def purge_stale_sessions(now: float | None = None) -> int:
    """Delete sessions older than SESSION_MAX_AGE (by the folder's last change). Returns how many went."""
    now = time.time() if now is None else now
    gone = 0
    for path in sessions_dir().iterdir() if sessions_dir().is_dir() else []:
        try:
            old = now - path.stat().st_mtime > SESSION_MAX_AGE
        except OSError:
            continue
        if old or not UPLOAD_ID_RE.match(path.name):
            shutil.rmtree(path, ignore_errors=True)
            gone += 1
    return gone


def start_upload(cid: str, city: str, design: str, size: Any, sha256: Any, meta: Any = None) -> dict:
    _check_pair(cid, city, design)
    if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_UPLOAD_BYTES:
        raise StudioError("size must be a whole number of bytes, at most 120 MB", 413 if isinstance(size, int) and size > 0 else 400)
    if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise StudioError("sha256 must be 64 lowercase hex characters")
    meta_raw = json.dumps(meta if meta is not None else {"id": cid, "city": city}).encode()
    if len(meta_raw) > MAX_META_BYTES:
        raise StudioError("meta is over 256 KB", 413)
    _clean_meta(meta_raw, cid, city)  # fail early, not at finish
    with _lock:
        sessions_dir().mkdir(parents=True, exist_ok=True)
        purge_stale_sessions()
        if sum(1 for _ in sessions_dir().iterdir()) >= MAX_SESSIONS:
            raise StudioError("Too many uploads in progress", 429)
        upload_id = uuid.uuid4().hex
        folder = _session_dir(upload_id)
        folder.mkdir(parents=True)
        (folder / "data.bin").touch()
        _write_session(upload_id, {"script_id": cid, "city": city, "design": design, "size": size, "sha256": sha256,
                                   "meta": meta_raw.decode(), "received": 0, "next_index": 0})
    return {"upload_id": upload_id, "chunk_size": CHUNK_SIZE}


def put_chunk(upload_id: str, index: int, body: bytes) -> dict:
    """Append chunk `index`. Chunks come in order; sending one again is fine if its bytes are identical."""
    if len(body) > CHUNK_SIZE:
        raise StudioError(f"A chunk is at most {CHUNK_SIZE} bytes", 413)
    if not body:
        raise StudioError("Empty chunk")
    with _lock:
        info = _read_session(upload_id)
        data = _session_dir(upload_id) / "data.bin"
        if 0 <= index < info["next_index"]:  # a retry of a chunk already stored
            with data.open("rb") as f:
                f.seek(index * CHUNK_SIZE)
                if f.read(len(body)) != body or len(body) != min(CHUNK_SIZE, info["received"] - index * CHUNK_SIZE):
                    raise StudioError("That chunk was already sent with different bytes", 409)
            return {"received": info["received"], "next_index": info["next_index"]}
        if index != info["next_index"]:
            raise StudioError(f"Expected chunk {info['next_index']}, got {index}", 409)
        if info["received"] + len(body) > info["size"]:
            raise StudioError("More bytes than the size announced at start", 413)
        if len(body) != CHUNK_SIZE and info["received"] + len(body) != info["size"]:
            raise StudioError(f"Only the last chunk may be shorter than {CHUNK_SIZE} bytes", 400)
        with data.open("ab") as f:
            f.write(body)
        info.update(received=info["received"] + len(body), next_index=index + 1)
        _write_session(upload_id, info)
    return {"received": info["received"], "next_index": info["next_index"]}


def finish_upload(upload_id: str) -> dict:
    """Check size and sha256, then run the same validation and atomic install as the single-request upload."""
    info = _read_session(upload_id)
    data = _session_dir(upload_id) / "data.bin"
    try:
        if info["received"] != info["size"] or data.stat().st_size != info["size"]:
            raise StudioError(f"Incomplete upload: {info['received']} of {info['size']} bytes", 409)
        digest = hashlib.sha256()
        with data.open("rb") as f:
            while chunk := f.read(_COPY_CHUNK):
                digest.update(chunk)
            if digest.hexdigest() != info["sha256"]:
                raise StudioError("sha256 does not match the bytes received", 400)
            f.seek(0)
            return store_upload(info["script_id"], info["city"], info["design"], f, info["meta"].encode())
    finally:
        drop_session(upload_id)


def requeue_worker(db: WMVDB, worker: str) -> int:
    """Put requests this worker claimed and never finished back in the queue."""
    ensure_schema(db)
    cur = db.conn.execute("UPDATE carousel_render_requests SET status='queued', started_at=NULL, worker=NULL "
                          "WHERE status='rendering' AND worker=?", (worker[:100],))
    db.conn.commit()
    return cur.rowcount
