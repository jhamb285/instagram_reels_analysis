"""Animation library (P5): the 17 styles with their example videos, plus the scripts that use each style.

The Library page shows one wall of every video (library_catalog.json: concept, script, hooks, opening line)
with a notes box per video, where Arpit speaks his views before the scripts get refined (library_notes).

Videos live in config.WMV_LIBRARY_DIR (the slim 720p renders) and are served by
library_routes at /wmv/media/library/<file>. Posters are one JPEG frame per video, made lazily
with ffmpeg and cached under WMV_MEDIA_DIR/library_posters (skipped when ffmpeg is missing).

Carousels are folders of JPG slides under WMV_LIBRARY_DIR/carousels/<id>/<city>/ (the renderer's out/
tree, copied as is). There is no catalogue: carousels() scans for meta.json (re-scanned every
CAROUSEL_SCAN_TTL seconds, so uploads appear without a restart) and the optional carousels/series.json
names and orders the series. Slides are served at /wmv/media/library-carousels/<id>/<city>/<style>/<file>.
"""
from __future__ import annotations

import functools
import json
import re
import shutil
import time
import subprocess
from pathlib import Path

from . import config, hook_scores, idea_caption, ideas_store, script_timing, store
from .db import WMVDB
from .styles import catalogue_json

VIDEO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,150}\.mp4$")
POSTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,150}\.jpg$")
POSTER_SECOND = 1.0
CATALOG_PATH = Path(__file__).with_name("library_catalog.json")
HOOK_BANK_PATH = Path(__file__).with_name("hook_bank.json")
HOOK_NOTE_PREFIX = "hook:"
HOOK_PICK_PREFIX = "hookpick:"
HOOK_PICKS = {"", "pick", "maybe", "no"}
NOTE_MAX_CHARS = 20_000

# Carousels: <WMV_LIBRARY_DIR>/carousels/<id>/<city>/{meta.json, <style>/01.jpg…NN.jpg, cover-a|b|c.jpg},
# exactly as the hyperframes carousel renderer writes out/. Found by scanning for meta.json.
CAROUSEL_DIRNAME = "carousels"
CAROUSEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")
CAROUSEL_CITY_RE = re.compile(r"^[a-z][a-z-]{0,30}$")
CAROUSEL_STYLE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
CAROUSEL_SLIDE_RE = re.compile(r"^(?:\d{2}|cover-[abcm])\.(?:jpg|mp4)$")
CAROUSEL_NUMBERED_RE = re.compile(r"^\d{2}\.jpg$")
CAROUSEL_HOOKS = ("a", "b", "c", "m")  # m = the animated cover (cover-m.mp4, poster cover-m.jpg)
CAROUSEL_MEDIA_TYPES = {".jpg": "image/jpeg", ".mp4": "video/mp4"}
CAROUSEL_CITY_ORDER = ("dubai", "bangalore")
CAROUSEL_SCAN_TTL = 10.0  # seconds; new uploads show up without a restart
CAROUSEL_NOTE_PREFIX = "carousel:"
CAROUSEL_PICK_PREFIX = "carouselpick:"
CAROUSEL_STYLE_PREFIX = "carouselstyle:"
CAROUSEL_HOOK_PREFIX = "carouselhook:"
_CAROUSEL_PREFIXES = (CAROUSEL_NOTE_PREFIX, CAROUSEL_PICK_PREFIX, CAROUSEL_STYLE_PREFIX, CAROUSEL_HOOK_PREFIX)
_carousel_cache: dict = {"key": None, "at": 0.0, "value": None}


class BadValue(ValueError):
    """A known notes key given a value it cannot hold (a pick outside pick/maybe/no, an unknown style)."""

_NOTES_SCHEMA = """
CREATE TABLE IF NOT EXISTS library_notes (
    file       TEXT PRIMARY KEY,
    text       TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""


def _inside(base: Path, name: str) -> Path | None:
    """Resolve `name` under `base`; None if it escapes base (traversal, symlink out) or is not a file."""
    root = base.resolve()
    path = (root / name).resolve()
    if path.parent != root or not path.is_file():
        return None
    return path


def video_path(name: str) -> Path | None:
    if not VIDEO_RE.match(name) or ".." in name:
        return None
    return _inside(config.WMV_LIBRARY_DIR, name)


def poster_dir() -> Path:
    return config.WMV_MEDIA_DIR / "library_posters"


def can_make_posters() -> bool:
    return shutil.which("ffmpeg") is not None


def poster_path(name: str) -> Path | None:
    """The cached poster for `<video stem>.jpg`, made on first request. None if impossible."""
    if not POSTER_RE.match(name) or ".." in name:
        return None
    video = video_path(name[:-4] + ".mp4")
    if video is None:
        return None
    out_dir = poster_dir()
    out = out_dir / name
    if out.is_file() and out.stat().st_mtime >= video.stat().st_mtime:
        return out
    if not can_make_posters():
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.jpg")
    try:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(POSTER_SECOND), "-i", str(video),
                        "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "5", str(tmp)],
                       check=True, timeout=30, capture_output=True)
        tmp.replace(out)
    except (subprocess.SubprocessError, OSError):
        tmp.unlink(missing_ok=True)
        return None
    return out


def check_files() -> dict:
    """Which styles.yaml example files are missing from the library dir, and which files there are unlisted."""
    base = config.WMV_LIBRARY_DIR
    listed = {e["file"] for s in catalogue_json() for e in s["examples"]}
    present = {p.name for p in base.glob("*.mp4")} if base.is_dir() else set()
    return {"dir": str(base), "dir_ok": base.is_dir(), "listed": len(listed),
            "missing": sorted(listed - present), "unlisted": sorted(present - listed)}


def scripts_by_style(db: WMVDB) -> dict[str, list[dict]]:
    store.ensure_schema(db)
    out: dict[str, list[dict]] = {}
    for s in store.list_scripts(db, limit=500):
        if s.get("style_id"):
            out.setdefault(s["style_id"], []).append(
                {"id": s["id"], "status": s["status"], "conceptTitle": s.get("conceptTitle") or "", "origin": s["origin"]})
    return out


def library(db: WMVDB) -> dict:
    files = check_files()
    missing = set(files["missing"])
    posters = can_make_posters()
    used = scripts_by_style(db)
    styles = []
    for s in catalogue_json():
        examples = []
        for e in s["examples"]:
            ok = e["file"] not in missing and files["dir_ok"]
            examples.append({**e, "exists": ok,
                             "url": f"media/library/{e['file']}" if ok else None,
                             "poster": f"media/library-posters/{e['file'][:-4]}.jpg" if ok and posters else None})
        styles.append({**s, "examples": examples, "scripts": used.get(s["id"], [])})
    return {"styles": styles, "files": files}


# ── Wall + notes ──

@functools.lru_cache(maxsize=1)
def catalog() -> dict:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


@functools.lru_cache(maxsize=1)
def hook_bank() -> dict:
    return json.loads(HOOK_BANK_PATH.read_text(encoding="utf-8"))


def hook_ids() -> set[str]:
    return {h["id"] for h in hook_bank()["hooks"]}


def known_file(name: str) -> bool:
    """A library video, a hook-bank key ('hook:<id>' views, 'hookpick:<id>' pick / maybe / no), or a
    carousel key ('carousel:<id>' views, 'carouselpick:<id>', 'carouselstyle:<id>', 'carouselhook:<id>')."""
    for prefix in (HOOK_NOTE_PREFIX, HOOK_PICK_PREFIX):
        if name.startswith(prefix):
            return name[len(prefix):] in hook_ids()
    for prefix in _CAROUSEL_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix):] in carousels()
    return any(item["file"] == name for item in catalog()["items"])


def _check_value(file: str, text: str) -> None:
    """Raise BadValue when a carousel pick / style / hook key is given something it cannot hold."""
    value = text.strip()
    if file.startswith(CAROUSEL_PICK_PREFIX) and value not in HOOK_PICKS:
        raise BadValue(f"Pick must be one of {sorted(HOOK_PICKS)}")
    if file.startswith(CAROUSEL_HOOK_PREFIX) and value not in ("", *CAROUSEL_HOOKS):
        raise BadValue("Cover hook must be a, b, c or m")
    if file.startswith(CAROUSEL_STYLE_PREFIX) and value:
        entry = carousels()[file[len(CAROUSEL_STYLE_PREFIX):]]
        if value not in {s for c in entry["cities"].values() for s in c["styles"]}:
            raise BadValue(f"Not a rendered style of this carousel: {value}")


# ── Carousels ──

def carousels_dir() -> Path:
    return config.WMV_LIBRARY_DIR / CAROUSEL_DIRNAME


def clear_carousel_cache() -> None:
    _carousel_cache.update(key=None, at=0.0, value=None)


def _carousel_url(cid: str, city: str, style: str, path: Path) -> str:
    # ?v=<mtime> so a re-render gets a new URL even though the browser caches images for a day.
    return f"media/library-carousels/{cid}/{city}/{style}/{path.name}?v={int(path.stat().st_mtime)}"


def _carousel_city(cid: str, city_dir: Path, meta: dict) -> dict:
    """One city of one carousel: its rendered styles with slide and cover URLs, plus the meta copy."""
    city = city_dir.name
    order = [s for s in meta.get("styles", []) if isinstance(s, str)]
    found = [p.name for p in sorted(city_dir.iterdir()) if p.is_dir() and CAROUSEL_STYLE_RE.match(p.name)]
    styles, slides, covers, motion = [], {}, {}, {}
    rendered_at = 0
    for style in [s for s in order if s in found] + [s for s in found if s not in order]:
        style_dir = city_dir / style
        numbered = sorted(p for p in style_dir.glob("*.jpg") if CAROUSEL_NUMBERED_RE.match(p.name))
        if not numbered:
            continue
        styles.append(style)
        rendered_at = max(rendered_at, *(int(p.stat().st_mtime) for p in numbered))
        slides[style] = [_carousel_url(cid, city, style, p) for p in numbered]
        covers[style] = {h: _carousel_url(cid, city, style, style_dir / f"cover-{h}.jpg")
                         for h in CAROUSEL_HOOKS if (style_dir / f"cover-{h}.jpg").is_file()}
        # A slide or cover is a motion slide when an MP4 of the same name sits next to its JPG (the poster).
        clips = {p.stem: _carousel_url(cid, city, style, p) for p in sorted(style_dir.glob("*.mp4"))
                 if CAROUSEL_SLIDE_RE.match(p.name) and (style_dir / f"{p.stem}.jpg").is_file()}
        if clips:
            motion[style] = clips
    count = meta.get("slides")
    motion_hooks = meta.get("motion_hooks")
    return {"title": meta.get("title", ""), "styles": styles, "slides": slides, "covers": covers,
            "rendered_at": rendered_at, "motion": motion, "motion_hooks": motion_hooks if isinstance(motion_hooks, dict) else {},
            "slide_count": len(count) if isinstance(count, list) else count,
            "hooks": meta.get("hooks", []), "caption": meta.get("caption", ""),
            "hashtags": meta.get("hashtags", []), "alt": meta.get("alt", []),
            "facts_used": meta.get("facts_used", meta.get("facts", []))}


def _scan_carousels(base: Path) -> dict[str, dict]:
    found: dict[str, dict] = {}
    if not base.is_dir():
        return found
    for meta_path in sorted(base.glob("*/*/meta.json")):
        city_dir = meta_path.parent
        cid, city = city_dir.parent.name, city_dir.name
        if not CAROUSEL_ID_RE.match(cid) or not CAROUSEL_CITY_RE.match(city):
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                continue
            city_entry = _carousel_city(cid, city_dir, meta)
        except (OSError, ValueError):
            continue  # half-uploaded or broken meta.json: skip until the next scan
        entry = found.setdefault(cid, {
            "id": cid, "series": str(meta.get("series") or cid[:1]).upper(), "title": meta.get("title", ""),
            "shape": meta.get("shape", ""), "mechanic": meta.get("mechanic", ""), "angle": meta.get("angle", ""),
            "date_bound": bool(meta.get("date_bound")), "cities": {}})
        entry["date_bound"] = entry["date_bound"] or bool(meta.get("date_bound"))
        entry["cities"][city] = city_entry
    for entry in found.values():  # Dubai first, then Bangalore, then anything else
        rank = {c: i for i, c in enumerate(CAROUSEL_CITY_ORDER)}
        entry["cities"] = dict(sorted(entry["cities"].items(), key=lambda kv: (rank.get(kv[0], 99), kv[0])))
        first = next(iter(entry["cities"].values()))
        entry["title"] = entry["title"] or first["title"]
        entry["rendered_at"] = max(c["rendered_at"] for c in entry["cities"].values())  # newest slide, any city
    return found


def carousels() -> dict[str, dict]:
    """Every carousel under carousels_dir(), keyed by id. Rescanned at most every CAROUSEL_SCAN_TTL seconds."""
    base = carousels_dir()
    now = time.monotonic()
    if _carousel_cache["key"] != str(base) or now - _carousel_cache["at"] >= CAROUSEL_SCAN_TTL:
        _carousel_cache.update(key=str(base), at=now, value=_scan_carousels(base))
    return _carousel_cache["value"]


def carousel_series() -> list[dict]:
    """Series names and order from carousels/series.json ([{code, name, ...}] or {code: name}); codes seen
    on carousels but not listed there are appended in letter order with no name."""
    listed: list[dict] = []
    try:
        raw = json.loads((carousels_dir() / "series.json").read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("series", [{"code": k, "name": v} for k, v in raw.items()])
        for s in raw if isinstance(raw, list) else []:
            if isinstance(s, dict) and s.get("code"):
                listed.append({**s, "code": str(s["code"]).upper(), "name": s.get("name", "")})
    except (OSError, ValueError):
        listed = []
    codes = {s["code"] for s in listed}
    extra = sorted({c["series"] for c in carousels().values()} - codes)
    return listed + [{"code": c, "name": ""} for c in extra]


def carousel_image_path(cid: str, city: str, style: str, name: str) -> Path | None:
    """A slide or cover (JPEG or MP4), or None for a bad name, a missing file or anything outside carousels_dir()."""
    if not (CAROUSEL_ID_RE.match(cid) and CAROUSEL_CITY_RE.match(city) and CAROUSEL_STYLE_RE.match(style)
            and CAROUSEL_SLIDE_RE.match(name)):
        return None
    root = carousels_dir().resolve()
    style_dir = carousels_dir() / cid / city / style
    if not style_dir.is_dir() or not style_dir.resolve().is_relative_to(root):
        return None
    return _inside(style_dir, name)


CAROUSEL_MOTIONS = ("none", "cover", "all")


def carousel_zip_parts(cid: str, city: str, style: str, hook: str,
                       motion: str | None = None) -> tuple[list[tuple[str, Path]], str] | None:
    """The slides to post in order (chosen cover first) and caption.txt text. None if not available.

    motion: None = today's behaviour (the MP4 wherever a slide has one); "none" = JPEGs only;
    "cover" = the MP4 of slide 1 (when it has one) and JPEGs for the rest; "all" = the MP4 wherever one exists.
    """
    if hook not in CAROUSEL_HOOKS or (motion is not None and motion not in CAROUSEL_MOTIONS):
        return None
    cover = carousel_image_path(cid, city, style, f"cover-{hook}.jpg")
    entry = carousels().get(cid)
    if cover is None or entry is None or city not in entry["cities"]:
        return None
    style_dir = cover.parent
    numbered = sorted(p for p in style_dir.glob("*.jpg") if CAROUSEL_NUMBERED_RE.match(p.name))

    def best(path: Path, allowed: bool) -> Path:  # the MP4 of a motion slide, else the JPEG
        clip = carousel_image_path(cid, city, style, path.stem + ".mp4") if allowed else None
        return clip or path

    cover = best(cover, motion != "none")
    files = [("01" + cover.suffix, cover)]
    for p in numbered:
        if p.name != "01.jpg":
            p = best(p, motion in (None, "all"))
            files.append((p.name, p))
    meta = entry["cities"][city]
    tags = " ".join("#" + str(t).lstrip("#") for t in meta["hashtags"])
    caption = (meta["caption"].strip() + ("\n\n" + tags if tags else "")).strip() + "\n"
    return files, caption


def carousels_with_views(saved: dict[str, dict]) -> list[dict]:
    """Carousels for the Library page in series order, each carrying views, pick, chosen style and cover."""
    order = {s["code"]: i for i, s in enumerate(carousel_series())}
    out = []
    for entry in sorted(carousels().values(), key=lambda c: (order.get(c["series"], 999), c["id"])):
        cid = entry["id"]
        note = saved.get(CAROUSEL_NOTE_PREFIX + cid, {})
        out.append({**entry, "file": CAROUSEL_NOTE_PREFIX + cid, "views": note.get("text", ""),
                    "views_updated_at": note.get("updated_at"),
                    "pick": saved.get(CAROUSEL_PICK_PREFIX + cid, {}).get("text", ""),
                    "style": saved.get(CAROUSEL_STYLE_PREFIX + cid, {}).get("text", ""),
                    "hook": saved.get(CAROUSEL_HOOK_PREFIX + cid, {}).get("text", "")})
    return out


def save_pick(db: WMVDB, hook_id: str, pick: str) -> dict:
    """Store pick / maybe / no for one hook ('' clears it). Raises ValueError for an unknown hook or value."""
    if pick not in HOOK_PICKS:
        raise ValueError(f"Pick must be one of {sorted(HOOK_PICKS)}")
    return save_note(db, HOOK_PICK_PREFIX + hook_id, pick)


def hooks_with_views(saved: dict[str, dict]) -> dict:
    """The hook bank for the Library page, each hook carrying its saved views and pick."""
    bank = hook_bank()
    hooks = []
    for h in bank["hooks"]:
        note = saved.get(HOOK_NOTE_PREFIX + h["id"], {})
        hooks.append({**h, "file": HOOK_NOTE_PREFIX + h["id"], "views": note.get("text", ""),
                      "views_updated_at": note.get("updated_at"),
                      "pick": saved.get(HOOK_PICK_PREFIX + h["id"], {}).get("text", "")})
    return {k: v for k, v in bank.items() if k not in ("hooks", "_about")} | {"hooks": hooks}


def ensure_notes_schema(db: WMVDB) -> None:
    db.conn.executescript(_NOTES_SCHEMA)


def notes(db: WMVDB) -> dict[str, dict]:
    ensure_notes_schema(db)
    rows = db.conn.execute("SELECT file, text, updated_at FROM library_notes WHERE text != ''").fetchall()
    return {r["file"]: {"text": r["text"], "updated_at": r["updated_at"]} for r in rows}


def save_note(db: WMVDB, file: str, text: str) -> dict:
    """Upsert one video's note; empty text clears it. Raises ValueError for an unknown video."""
    if not known_file(file):
        raise ValueError(f"Not a library video: {file}")
    _check_value(file, text)
    ensure_notes_schema(db)
    now = time.time()
    db.conn.execute("INSERT INTO library_notes(file, text, updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(file) DO UPDATE SET text=excluded.text, updated_at=excluded.updated_at",
                    (file, text.strip()[:NOTE_MAX_CHARS], now))
    db.conn.commit()
    return {"file": file, "updated_at": now}


OVERRIDE_FIELDS = ("title", "caption")
OVERRIDE_LIMITS = {"title": 200, "caption": 4000}


def override_key(field: str, key: str) -> str:
    return f"{field}:{key}"


def _is_item(key: str) -> bool:
    return any(item["file"] == key for item in catalog()["items"]) or key in carousels()


def save_override(db: WMVDB, key: str, field: str, text: str) -> dict:
    """Store a title or caption override for a video file or a carousel id ('' clears it). ValueError when the key is unknown."""
    if field not in OVERRIDE_FIELDS:
        raise BadValue(f"field must be one of {list(OVERRIDE_FIELDS)}")
    if not _is_item(key):
        raise ValueError(f"Not a library video or carousel: {key}")
    if len(text) > OVERRIDE_LIMITS[field]:
        raise BadValue(f"{field} is over {OVERRIDE_LIMITS[field]} characters")
    ensure_notes_schema(db)
    db.conn.execute("INSERT INTO library_notes(file, text, updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(file) DO UPDATE SET text=excluded.text, updated_at=excluded.updated_at",
                    (override_key(field, key), text.strip(), time.time()))
    db.conn.commit()
    return {"key": key, field: text.strip()}


# ── Videos registered against an existing idea (POST /api/ideas/{id}/outputs) ──

VIDEO_CITIES = ("", "dubai", "bangalore")
IDEA_CONCEPT_PREFIX = "idea-"


class OutputError(ValueError):
    """A video registration the library cannot accept. `status` is the HTTP code the route answers with."""
    status = 400


class OutputNotFound(OutputError):
    status = 404


class OutputConflict(OutputError):
    status = 409


def _owned_script(db: WMVDB, idea_id: int, script_id: int) -> dict:
    script = store.get_script(db, script_id, with_versions=False)
    if script is None:
        raise OutputNotFound(f"Script {script_id} not found")
    if script["idea_id"] != idea_id:
        raise OutputError(f"Script {script_id} does not belong to this idea")
    return script


def _check_video_request(db: WMVDB, idea_id: int, file: str, city: str, script_id: int | None) -> None:
    if not ideas_store.is_feature_idea(db.get_node(idea_id)):
        raise OutputNotFound(f"Idea {idea_id} not found")
    if not VIDEO_RE.match(file):
        raise OutputError(f"Not a valid video file name: {file!r} (letters, digits, _ . - and a .mp4 ending)")
    if city not in VIDEO_CITIES:
        raise OutputError(f"city must be one of {list(VIDEO_CITIES)}")
    if video_path(file) is None:
        raise OutputNotFound(f"{file} is not in the library folder yet; copy it there first")
    if script_id is not None:
        _owned_script(db, idea_id, script_id)


def register_video(db: WMVDB, idea_id: int, file: str, city: str = "", script_id: int | None = None,
                   design: str = "", cut: str | None = None, hook: str | None = None) -> tuple[dict, bool]:
    """Record a finished video file against an existing idea; returns (output, created).

    The number is the next free video number (above every catalogue number, see ideas_store.add_output), so
    catalogue videos are never renumbered. Posting a file again returns its existing output; a file that
    belongs to another idea is a conflict. The idea moves to stage made."""
    store.ensure_schema(db)
    _check_video_request(db, idea_id, file, city, script_id)
    row = db.conn.execute("SELECT id, idea_id FROM idea_outputs WHERE kind='video' AND key=? ORDER BY id LIMIT 1",
                          (file,)).fetchone()
    if row is not None and row["idea_id"] != idea_id:
        raise OutputConflict(f"{file} is already recorded against idea {row['idea_id']}")
    if row is not None:
        ideas_store.refresh_stage(db, idea_id)
        return next(o for o in ideas_store.list_outputs(db, idea_id) if o["id"] == row["id"]), False
    output = ideas_store.add_output(db, idea_id, "video", file, city=city, design=design, script_id=script_id,
                                     cut=cut, hook_id=hook)
    return output, True


def register_carousel(db: WMVDB, idea_id: int, cid: str, city: str, design: str = "",
                      script_id: int | None = None) -> tuple[dict, bool]:
    """Record a carousel already in the library (carousels/<id>/<city>/meta.json, optionally rendered in `design`)
    against an existing idea, for any city that has a folder there; returns (output, created). Same rules as register_video: posting it again returns the
    existing output, a carousel city recorded against another idea is a conflict, and the idea moves to made."""
    store.ensure_schema(db)
    if not ideas_store.is_feature_idea(db.get_node(idea_id)):
        raise OutputNotFound(f"Idea {idea_id} not found")
    if not CAROUSEL_ID_RE.match(cid or ""):
        raise OutputError(f"Not a valid carousel id: {cid!r}")
    # The library folder is the city list: any city the carousel was copied in for (dubai, bangalore, mumbai,
    # delhi, ...) can be attached, so a new city needs no code change.
    if not CAROUSEL_CITY_RE.match(city or ""):
        raise OutputError(f"Not a valid carousel city: {city!r}")
    if design and not CAROUSEL_STYLE_RE.match(design):
        raise OutputError(f"Not a valid carousel style: {design!r}")
    city_dir = carousels_dir() / cid / city
    if not (city_dir / "meta.json").is_file():
        raise OutputNotFound(f"Carousel {cid} ({city}) is not in the library folder yet; copy it there first")
    if design and not (city_dir / design).is_dir():
        raise OutputNotFound(f"Carousel {cid} ({city}) has no {design} slides in the library folder")
    if script_id is not None:
        _owned_script(db, idea_id, script_id)
    row = db.conn.execute("SELECT id, idea_id FROM idea_outputs WHERE kind='carousel' AND key=? AND city=? "
                          "ORDER BY id LIMIT 1", (cid, city)).fetchone()
    if row is not None and row["idea_id"] != idea_id:
        raise OutputConflict(f"Carousel {cid} ({city}) is already recorded against idea {row['idea_id']}")
    created = row is None or not db.conn.execute(
        "SELECT 1 FROM idea_outputs WHERE kind='carousel' AND key=? AND city=? AND design=?", (cid, city, design)).fetchone()
    output = ideas_store.add_output(db, idea_id, "carousel", cid, city=city, design=design, script_id=script_id)
    return output, created


def _opening_line(script: dict, idea: dict) -> str:
    """The script's picked hook, else its first hook, else the idea's first hook line."""
    hooks = script["draft"].get("hooks") if script else None
    hooks = hooks if isinstance(hooks, dict) else {}
    said = {k: str(h.get("say") or "") for k, h in hooks.items() if isinstance(h, dict)}
    pick = str(script.get("hook_pick") or "").lower() if script else ""
    for key in (pick, *sorted(said)):
        if said.get(key):
            return said[key]
    return next((h["line"] for h in idea["hooks"] if h.get("line")), "")


def _idea_script(db: WMVDB, idea_id: int, script_id: int | None) -> dict:
    """The output's script, else the idea's newest reel script ({} when it has none)."""
    if script_id:
        found = store.get_script(db, script_id, with_versions=False)
        if found:
            return found
    newest = store.list_scripts(db, idea_id=idea_id, limit=1)
    return store.get_script(db, newest[0]["id"], with_versions=False) if newest else {}


def _script_hooks(script: dict, idea: dict, opening: str) -> list[dict]:
    """The concept's hook list: the script's hooks a/b/c when it has them, else the idea's own hook lines."""
    drafted = script["draft"].get("hooks") if script else None
    if isinstance(drafted, dict) and drafted:
        pick = str(script.get("hook_pick") or "").lower()
        return [{"hook": k.upper(), "line": str(h.get("say") or ""), "built": True,
                 "pick": k == pick or (not pick and str(h.get("say") or "") == opening)}
                for k, h in sorted(drafted.items()) if isinstance(h, dict) and h.get("say")]
    return [{"hook": str(h.get("id", "")).upper(), "line": h["line"], "built": True, "pick": h["line"] == opening}
            for h in idea["hooks"] if h.get("line")]


def wall_lines(draft: dict) -> list[dict]:
    """A script's lines as the wall shows them: spoken text, on-screen text, what is seen, and whether it is voiced.
    Lines with neither words nor on-screen text are left out."""
    out = []
    for line in draft.get("lines") or []:
        if not isinstance(line, dict):
            continue
        say, on_screen = str(line.get("say") or ""), str(line.get("on_screen") or "")
        if not say and not on_screen:
            continue
        voiced = line["voiced"] if isinstance(line.get("voiced"), bool) else bool(say)
        out.append({"say": say, "on_screen": on_screen, "visual": str(line.get("visual") or ""), "voiced": voiced})
    return out


def _wall_hooks(idea: dict, script: dict, opening: str) -> list[dict]:
    """The idea's own hooks (the first-class ones), else the script's a-e hooks, in the wall's hook shape."""
    if idea["hooks"]:
        return [{"hook": h["id"].upper(), "line": h["line"], "built": bool(h.get("built", True)), "pick": bool(h.get("pick")),
                 "on_screen": h.get("sub", ""), "visual": h.get("visual", ""), "format": h.get("format", "")}
                for h in idea["hooks"]]
    return _script_hooks(script, idea, opening)


def _db_concept(idea: dict, script: dict, base: dict) -> dict:
    """`base` (a catalogue concept or an idea concept) with the idea's current script lines and hooks from the database."""
    draft = script["draft"]
    timing = script_timing.analyse(draft.get("lines"), draft.get("recovered"))
    return {**base, "script": wall_lines(draft), "hooks": _wall_hooks(idea, script, _opening_line(script, idea)),
            "script_source": "database", "script_id": script["id"], "idea_id": idea["id"],
            "recovered": bool(draft.get("recovered")), **timing}


def _idea_concept(idea: dict, script: dict, opening: str) -> dict:
    base = {"id": IDEA_CONCEPT_PREFIX + str(idea["id"]), "code": idea["code"], "name": idea["title"],
            "idea": idea["pitch"], "script": [], "hooks": _script_hooks(script, idea, opening)}
    return _db_concept(idea, script, base) if script else base


def _catalogue_concepts(db: WMVDB, concepts: list[dict]) -> list[dict]:
    """The catalogue's concepts; one whose idea has a script shows that script (from the database) instead."""
    out = []
    for concept in concepts:
        idea_id = ideas_store.find_by_key(db, f"video-concept:{concept['id']}")
        script = _idea_script(db, idea_id, None) if idea_id is not None else {}
        if script and wall_lines(script["draft"]):
            out.append(_db_concept(ideas_store.to_public(db.get_node(idea_id)), script, concept))
        else:
            out.append({**concept, "script_source": "catalogue"})
    return out


def _idea_videos(db: WMVDB, known: set[str], present: set[str]) -> tuple[list[dict], list[dict]]:
    """(concepts, items) for videos recorded against ideas that the catalogue does not list, in number order.
    Items have the catalogue item shape, so the Library page draws them the same way."""
    store.ensure_schema(db)
    rows = db.conn.execute(
        "SELECT o.idea_id, o.script_id, o.key, o.city, o.design FROM idea_outputs o JOIN nodes n ON n.id=o.idea_id "
        "WHERE o.kind='video' ORDER BY COALESCE(json_extract(n.meta_json, '$.number'), 1e9), o.idea_id, "
        "COALESCE(o.seq, 1e9), o.number, o.id").fetchall()
    concepts: dict[int, dict] = {}
    items: list[dict] = []
    for row in rows:
        file = row["key"]
        if file in known or file not in present or any(i["file"] == file for i in items):
            continue
        node = db.get_node(row["idea_id"])
        if node is None or node["type"] != "idea":
            continue
        idea = ideas_store.to_public(node)
        script = _idea_script(db, idea["id"], row["script_id"])
        line = _opening_line(script, idea)
        if idea["id"] not in concepts:
            concepts[idea["id"]] = _idea_concept(idea, script, line)
        items.append({"file": file, "concept": IDEA_CONCEPT_PREFIX + str(idea["id"]), "kind": "full",
                      "style": row["design"] or (script.get("style_id") if script else "") or "",
                      "city": row["city"], "line": line, "shows": idea["pitch"],
                      "caption": idea_caption.build_caption(script.get("draft") or {}, row["city"],
                                                            str(script.get("city") or ""))})
    return list(concepts.values()), items


def _output_links(db: WMVDB) -> dict[tuple[str, str], dict]:
    """{(kind, key): {idea_id, number, code, legacy_code, stale}} from idea_outputs (the first idea wins; stale if any
    piece is). `code` is the piece number under its idea (17.2), `legacy_code` the old V-/C- number."""
    store.ensure_schema(db)
    links: dict[tuple[str, str], dict] = {}
    for row in db.conn.execute(
            "SELECT o.idea_id, o.kind, o.key, o.city, o.number, o.seq, o.stale, json_extract(n.meta_json, '$.number') AS idea_number "
            "FROM idea_outputs o JOIN nodes n ON n.id=o.idea_id ORDER BY o.id"):
        link = links.setdefault((row["kind"], row["key"]), {"idea_id": row["idea_id"], "number": row["number"], "stale": False,
                                                          "code": ideas_store.piece_code(row["idea_number"], row["seq"]),
                                                          "city_codes": {}})
        if row["city"] and row["seq"]:
            link["city_codes"].setdefault(row["city"], ideas_store.piece_code(row["idea_number"], row["seq"]))
        link["stale"] = link["stale"] or bool(row["stale"])
        link["number"] = link["number"] or row["number"]
    return links


def _idea_summaries(db: WMVDB, ids: set[int]) -> dict[int, dict]:
    out = {}
    for idea_id in ids:
        node = db.get_node(idea_id)
        if node is None or node["type"] != "idea":
            continue
        idea = ideas_store.to_public(node)
        out[idea_id] = {**{k: idea[k] for k in ("id", "code", "title", "pillar", "emotion", "format", "storyline")},
                        "reel": ideas_store.page_links(db, idea_id, []).get("reel", "")}  # 'reels#<node id>' when made from a saved reel
    return out


def _carousel_with_scores(db: WMVDB, entry: dict) -> dict:
    """The carousel entry with each cover hook carrying its score (a copy: the scan cache is never modified)."""
    cities = {city: {**data, "hooks": [{**h, "score": hook_scores.get(db, h.get("cover", ""))} if isinstance(h, dict) else h
                                       for h in data.get("hooks", [])]}
              for city, data in entry["cities"].items()}
    return {**entry, "cities": cities}


def _post_summaries(db: WMVDB) -> dict[str, dict]:
    """{'video:<file>' | 'carousel:<id>': {id, status, permalink}} for the latest post of each item."""
    from . import publish  # late: publish imports this module
    return {k: publish.post_summary(p) for k, p in publish.posts_by_item(db).items()}


def wall(db: WMVDB) -> dict:
    """Every video in concept order (full → hooks → tests → studies), with its style name and note, its catalogue
    number, the idea it came from, whether its script changed since it was made, and its opening line's hook score.
    Carousels carry the same (`code` 17.2 and legacy `legacy_code` C-nn from idea_outputs) plus a score per cover hook; title and caption
    overrides (PATCH /api/library/items) replace the defaults."""
    cat = catalog()
    present = ({p.name: int(p.stat().st_mtime) for p in config.WMV_LIBRARY_DIR.glob("*.mp4")}
               if config.WMV_LIBRARY_DIR.is_dir() else {})
    posters = can_make_posters()
    styles = {s["id"]: {"name": s["name"], "sub": s["sub"]} for s in catalogue_json()}
    kind_order = {k: i for i, k in enumerate(cat["kinds"])}
    concept_order = {c["id"]: i for i, c in enumerate(cat["concepts"])}
    names = {c["id"]: c["name"] for c in cat["concepts"]}
    saved = notes(db)
    posts = _post_summaries(db)
    links = _output_links(db)
    summaries = _idea_summaries(db, {link["idea_id"] for link in links.values()})
    numbers = ideas_store.video_catalogue_numbers(cat)
    items = sorted(cat["items"], key=lambda i: (concept_order[i["concept"]], kind_order[i["kind"]], i.get("hook", "")))
    idea_concepts, idea_items = _idea_videos(db, {i["file"] for i in items}, set(present))
    names.update({c["id"]: c["name"] for c in idea_concepts})
    items += idea_items  # recorded against an idea, not in the catalogue: after it, in number order
    videos = []
    for item in items:
        ok = item["file"] in present
        stem = item["file"][:-4]
        link = links.get(("video", item["file"]), {})
        videos.append({**item, "exists": ok, "rendered_at": present.get(item["file"], 0), "url": f"media/library/{item['file']}" if ok else None,
                       "poster": f"media/library-posters/{stem}.jpg" if ok and posters else None,
                       "views": saved.get(item["file"], {}).get("text", ""),
                       "views_updated_at": saved.get(item["file"], {}).get("updated_at"),
                       "number": link.get("number") or numbers.get(item["file"]),
                       "code": link.get("code", ""),
                       "legacy_code": ideas_store.legacy_code("video", link.get("number") or numbers.get(item["file"])),
                       "idea": summaries.get(link.get("idea_id")), "stale": bool(link.get("stale")),
                       "hook_score": hook_scores.get(db, item.get("line", "")),
                       "title": saved.get(override_key("title", item["file"]), {}).get("text") or names.get(item["concept"], ""),
                       "caption": saved.get(override_key("caption", item["file"]), {}).get("text") or item.get("caption", ""),
                       "post": posts.get(f"video:{item['file']}")})
    carousel_items = []
    for entry in carousels_with_views(saved):
        link = links.get(("carousel", entry["id"]), {})
        number = link.get("number")
        carousel_items.append({
            **_carousel_with_scores(db, entry), "number": number, "number_label": ideas_store.legacy_code("carousel", number),
            "code": link.get("code", ""), "city_codes": link.get("city_codes", {}),
            "legacy_code": ideas_store.legacy_code("carousel", number),
            "idea": summaries.get(link.get("idea_id")), "stale": bool(link.get("stale")),
            "title_default": entry["title"],
            "title": saved.get(override_key("title", entry["id"]), {}).get("text") or entry["title"],
            "caption": saved.get(override_key("caption", entry["id"]), {}).get("text", ""),
            "post": posts.get(f"carousel:{entry['id']}")})
    return {"concepts": [*_catalogue_concepts(db, cat["concepts"]), *idea_concepts], "kinds": cat["kinds"], "styles": styles, "videos": videos,
            "hook_bank": hooks_with_views(saved), "carousel_series": carousel_series(),
            "carousels": carousel_items}
