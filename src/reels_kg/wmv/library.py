"""Animation library (P5): the 17 styles with their example videos, plus the scripts that use each style.

The Library page shows one wall of every video (library_catalog.json: concept, script, hooks, opening line)
with a notes box per video, where Arpit speaks his views before the scripts get refined (library_notes).

Videos live in config.WMV_LIBRARY_DIR (the slim 720p renders) and are served by
library_routes at /wmv/media/library/<file>. Posters are one JPEG frame per video, made lazily
with ffmpeg and cached under WMV_MEDIA_DIR/library_posters (skipped when ffmpeg is missing).
"""
from __future__ import annotations

import functools
import json
import re
import shutil
import time
import subprocess
from pathlib import Path

from . import config, store
from .db import WMVDB
from .styles import catalogue_json

VIDEO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,150}\.mp4$")
POSTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,150}\.jpg$")
POSTER_SECOND = 1.0
CATALOG_PATH = Path(__file__).with_name("library_catalog.json")
NOTE_MAX_CHARS = 20_000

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


def known_file(name: str) -> bool:
    return any(item["file"] == name for item in catalog()["items"])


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
    ensure_notes_schema(db)
    now = time.time()
    db.conn.execute("INSERT INTO library_notes(file, text, updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(file) DO UPDATE SET text=excluded.text, updated_at=excluded.updated_at",
                    (file, text.strip()[:NOTE_MAX_CHARS], now))
    db.conn.commit()
    return {"file": file, "updated_at": now}


def wall(db: WMVDB) -> dict:
    """Every video in concept order (full → hooks → tests → studies), with its style name and note."""
    cat = catalog()
    present = {p.name for p in config.WMV_LIBRARY_DIR.glob("*.mp4")} if config.WMV_LIBRARY_DIR.is_dir() else set()
    posters = can_make_posters()
    styles = {s["id"]: {"name": s["name"], "sub": s["sub"]} for s in catalogue_json()}
    kind_order = {k: i for i, k in enumerate(cat["kinds"])}
    concept_order = {c["id"]: i for i, c in enumerate(cat["concepts"])}
    saved = notes(db)
    items = sorted(cat["items"], key=lambda i: (concept_order[i["concept"]], kind_order[i["kind"]], i.get("hook", "")))
    videos = []
    for item in items:
        ok = item["file"] in present
        stem = item["file"][:-4]
        videos.append({**item, "exists": ok, "url": f"media/library/{item['file']}" if ok else None,
                       "poster": f"media/library-posters/{stem}.jpg" if ok and posters else None,
                       "views": saved.get(item["file"], {}).get("text", ""),
                       "views_updated_at": saved.get(item["file"], {}).get("updated_at")})
    return {"concepts": cat["concepts"], "kinds": cat["kinds"], "styles": styles, "videos": videos}
