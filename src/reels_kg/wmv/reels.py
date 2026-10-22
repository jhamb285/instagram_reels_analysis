"""Saved reels page: the imported `reel` nodes, their thumbnails, and links Kronus never analysed.

Reel nodes come from ingest_reels (meta: url, shortcode, post_type, category, hook_rating, summary,
analysis, entities...). Pending links live in a small `pending_links` table, seeded once with the
URLs Arpit sent to Kronus that never got analysed. Each reel/link says whether the copier can take
it and, if a reference for that URL already exists, which ref/script it became (so the page links
to it instead of queueing it again).
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Iterable

from . import config, store
from .db import WMVDB

THUMB_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,80}\.jpg$")
THUMB_SECOND = 1.0
THUMB_WIDTH = 360
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
VIDEO_EXTS = (".mp4", ".mov", ".webm")
SORTS = ("newest", "rating")
# Links sent to Kronus that never got analysed (seeded once; the importer adds Kronus' own pending rows).
SEED_PENDING = (
    "https://www.instagram.com/p/DWDnCHVkrqR/",
    "https://www.instagram.com/p/DXUXTTkAdWv/",
    "https://www.instagram.com/reel/DYnNdmBvMp6/",
    "https://x.com/karpathy/status/2039805659525644595",
)
_SEEDED_KEY = "pending_links_seeded"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_links (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    url        TEXT NOT NULL UNIQUE,
    shortcode  TEXT,
    note       TEXT NOT NULL DEFAULT '',
    source     TEXT NOT NULL DEFAULT 'kronus',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
"""


def ensure_schema(db: WMVDB) -> None:
    store.ensure_schema(db)
    db.conn.executescript(_SCHEMA)
    if db.conn.execute("SELECT 1 FROM wmv_meta WHERE key=?", (_SEEDED_KEY,)).fetchone() is None:
        for url in SEED_PENDING:
            add_pending(db, url, source="kronus", note="Sent to Kronus, never analysed", commit=False)
        db.conn.execute("INSERT OR REPLACE INTO wmv_meta(key, value) VALUES(?, '1')", (_SEEDED_KEY,))
    db.conn.commit()


# ── URLs ──

def normalize(url: str) -> str:
    """The copier's canonical form of a URL (refs.url uses it), or the trimmed input if it has none."""
    from ..download import normalize_url

    url = url.strip()
    try:
        return normalize_url(url)
    except (ValueError, AttributeError):
        return url


def shortcode_of(url: str) -> str | None:
    from ..download import extract_shortcode

    try:
        return extract_shortcode(url)
    except ValueError:
        return None


def copy_support(url: str | None, post_type: str | None = None) -> tuple[bool, str]:
    """(can the copier take it, reason if not). IG /p/ posts are carousels, which it rejects today."""
    from .blueprint import MediaError, canonical_url

    if not url or not url.startswith("http"):
        return False, "no source link"
    if post_type == "carousel" or re.search(r"instagram\.com/p/", url):
        return False, "carousel — not supported yet"
    try:
        canonical_url(url)
    except MediaError as e:
        return False, str(e)
    return True, ""


def add_pending(db: WMVDB, url: str, source: str = "web", note: str = "", commit: bool = True) -> bool:
    """Insert a pending link (idempotent on the canonical URL). True if it was new."""
    norm = normalize(url)
    cur = db.conn.execute("INSERT OR IGNORE INTO pending_links(url, shortcode, note, source) VALUES(?, ?, ?, ?)",
                          (norm, shortcode_of(norm), note, source))
    if commit:
        db.conn.commit()
    return cur.rowcount > 0


# ── Refs (copy-button dedupe) ──

def ref_links(db: WMVDB) -> dict[str, dict]:
    """refs.url → {ref_id, status, script_id, script_status, job_id, error}; the newest script per ref."""
    out: dict[str, dict] = {}
    for r in db.conn.execute("SELECT id, url, status, meta_json, error_message FROM refs"):
        meta = json.loads(r["meta_json"] or "{}")
        out[r["url"]] = {"ref_id": r["id"], "status": r["status"], "job_id": meta.get("job_id"),
                         "error": r["error_message"], "script_id": None, "script_status": None,
                         "shortcode": meta.get("shortcode")}
    by_id = {v["ref_id"]: v for v in out.values()}
    for s in db.conn.execute("SELECT id, reference_id, status FROM scripts WHERE reference_id IS NOT NULL "
                             "ORDER BY id"):
        if s["reference_id"] in by_id:
            by_id[s["reference_id"]].update(script_id=s["id"], script_status=s["status"])
    return out


def _copy_state(url: str | None, post_type: str | None, refs: dict[str, dict],
                refs_by_code: dict[str, dict]) -> dict:
    ok, reason = copy_support(url, post_type)
    ref = refs.get(normalize(url)) if url else None
    if ref is None and url:
        code = shortcode_of(url)
        ref = refs_by_code.get(code) if code else None
    return {"supported": ok, "reason": reason, "ref": ref}


# ── Listing ──

def thumb_url(shortcode: str | None) -> str | None:
    name = f"{shortcode}.jpg" if shortcode else ""
    if not THUMB_RE.match(name):
        return None
    return f"media/reel-thumbs/{name}" if (config.WMV_REEL_THUMBS_DIR / name).is_file() else None


def pretty_title(display_name: str, fallback: str) -> str:
    if not display_name:
        return fallback
    text = display_name.replace("-", " ").replace("_", " ").strip()
    return text[:1].upper() + text[1:]


def _card(row: Any, refs: dict[str, dict], refs_by_code: dict[str, dict]) -> dict:
    meta = json.loads(row["meta_json"] or "{}")
    shortcode = meta.get("shortcode")
    post_type = meta.get("post_type") or "reel"
    rating = meta.get("hook_rating")
    return {
        "id": row["id"], "title": pretty_title(meta.get("display_name", ""), row["title"]),
        "url": meta.get("url"), "shortcode": shortcode, "post_type": post_type,
        "saved_at": meta.get("saved_at") or row["created_at"], "category": meta.get("category") or "",
        "hook_rating": rating if isinstance(rating, (int, float)) and rating > 0 else None, "hook_text": meta.get("hook_text") or row["body"] or "",
        "summary": meta.get("summary", ""), "topic": meta.get("topic", ""),
        "duration_seconds": meta.get("duration_seconds"), "image_count": meta.get("image_count") or 0,
        "thumb": thumb_url(shortcode),
        "copy": _copy_state(meta.get("url"), post_type, refs, refs_by_code),
        "_search": " ".join(str(x) for x in (
            row["title"], meta.get("display_name"), meta.get("hook_text"), meta.get("hook_description"),
            meta.get("category"), meta.get("summary"), meta.get("topic"), meta.get("niche"),
            meta.get("target_audience"), shortcode, *(e.get("name", "") for e in meta.get("entities") or []),
        ) if x).lower(),
    }


def _reel_rows(db: WMVDB) -> list[Any]:
    # Imported (from_brain) reels only: copier-made reel nodes show up via their ref instead.
    return db.conn.execute(
        "SELECT * FROM nodes WHERE type='reel' AND json_valid(meta_json) "
        "AND json_extract(meta_json, '$.from_brain') = 1 ORDER BY id").fetchall()


def _refs(db: WMVDB) -> tuple[dict[str, dict], dict[str, dict]]:
    refs = ref_links(db)
    return refs, {v["shortcode"]: v for v in refs.values() if v.get("shortcode")}


def _matches(card: dict, words: Iterable[str]) -> bool:
    return all(w in card["_search"] for w in words)


def list_reels(db: WMVDB, q: str = "", category: str = "", post_type: str = "", sort: str = "newest") -> dict:
    ensure_schema(db)
    refs, by_code = _refs(db)
    cards = [_card(r, refs, by_code) for r in _reel_rows(db)]
    categories: dict[str, int] = {}
    types: dict[str, int] = {}
    for c in cards:
        if c["category"]:
            categories[c["category"]] = categories.get(c["category"], 0) + 1
        types[c["post_type"]] = types.get(c["post_type"], 0) + 1
    words = [w for w in q.lower().split() if w]
    shown = [c for c in cards if (not category or c["category"] == category)
             and (not post_type or c["post_type"] == post_type) and _matches(c, words)]
    shown.sort(key=lambda c: c["saved_at"] or "", reverse=True)
    if sort == "rating":
        shown.sort(key=lambda c: c["hook_rating"] if isinstance(c["hook_rating"], (int, float)) else -1,
                   reverse=True)
    for c in shown:
        c.pop("_search", None)
    reel_urls = {normalize(c["url"]) for c in cards if c["url"]}
    return {
        "reels": shown, "total": len(cards),
        "categories": [{"name": k, "count": v} for k, v in sorted(categories.items(), key=lambda kv: (-kv[1], kv[0]))],
        "post_types": [{"name": k, "count": v} for k, v in sorted(types.items(), key=lambda kv: (-kv[1], kv[0]))],
        "pending": list_pending(db, refs, by_code, skip_urls=reel_urls),
    }


def list_pending(db: WMVDB, refs: dict[str, dict] | None = None, by_code: dict[str, dict] | None = None,
                 skip_urls: set[str] | None = None) -> list[dict]:
    ensure_schema(db)
    if refs is None or by_code is None:
        refs, by_code = _refs(db)
    out = []
    for r in db.conn.execute("SELECT * FROM pending_links ORDER BY id"):
        if skip_urls and r["url"] in skip_urls:  # analysed since: it is a card now
            continue
        code = r["shortcode"] or ""
        post_type = "tweet" if code.startswith("tw_") else "carousel" if "instagram.com/p/" in r["url"] else "reel"
        out.append({"id": r["id"], "url": r["url"], "shortcode": r["shortcode"], "note": r["note"],
                    "source": r["source"], "created_at": r["created_at"], "post_type": post_type,
                    "copy": _copy_state(r["url"], post_type, refs, by_code)})
    return out


def reel_detail(db: WMVDB, node_id: int) -> dict | None:
    ensure_schema(db)
    row = db.conn.execute("SELECT * FROM nodes WHERE id=? AND type='reel'", (node_id,)).fetchone()
    if row is None:
        return None
    refs, by_code = _refs(db)
    card = _card(row, refs, by_code)
    card.pop("_search", None)
    meta = json.loads(row["meta_json"] or "{}")
    hood = db.neighbourhood(node_id, hops=1) or {"neighbours": [], "edges": []}
    weights = {e["target"] if e["source"] == node_id else e["source"]: (e["type"], e["weight"]) for e in hood["edges"]}
    related = [{"id": n["id"], "type": n["type"], "title": n["title"], "status": n["status"],
                "edge": weights.get(n["id"], ("", 0))[0], "href": f"./#node={n['id']}"}
               for n in hood["neighbours"]]
    related.sort(key=lambda n: -weights.get(n["id"], ("", 0))[1])
    keep = ("hook_description", "target_audience", "pacing", "visual_quality", "has_face", "has_call_to_action",
            "niche", "pillar", "hook_type", "analyzed_at", "description")
    return {**card, **{k: meta.get(k) for k in keep}, "analysis": meta.get("analysis") or [],
            "entities": meta.get("entities") or [], "related": related, "node_href": f"./#node={node_id}"}


# ── Thumbnails ──

def thumb_path(name: str) -> Path | None:
    """A file in WMV_REEL_THUMBS_DIR; None if the name is odd or it escapes the dir."""
    from .library import _inside

    if not THUMB_RE.match(name) or ".." in name:
        return None
    return _inside(config.WMV_REEL_THUMBS_DIR, name)


def _first_image(folder: Path) -> Path | None:
    def order(p: Path) -> tuple[int, str]:
        m = re.search(r"_(\d+)$", p.stem)
        return (int(m.group(1)) if m else 0, p.name)

    images = sorted((p for p in folder.iterdir() if p.suffix.lower() in IMAGE_EXTS and p.is_file()), key=order)
    return images[0] if images else None


def _media_from(path: Path) -> Path | None:
    if path.is_dir():
        return _first_image(path)
    if path.is_file() and path.suffix.lower() in VIDEO_EXTS + IMAGE_EXTS:
        return path
    return None


def find_media(shortcode: str, local_path: str | None, video_dirs: Iterable[Path]) -> Path | None:
    """The reel's own local_path first, then <dir>/<shortcode>.<video|image> or a <dir>/<shortcode>/ image folder."""
    candidates: list[Path] = []
    if local_path and local_path.startswith("["):  # carousels store a JSON list of slide paths
        candidates += [Path(p).expanduser() for p in json.loads(local_path)[:1]]
    elif local_path:
        candidates.append(Path(local_path).expanduser())
    for base in video_dirs:
        base = Path(base).expanduser()
        candidates += [base / f"{shortcode}{ext}" for ext in VIDEO_EXTS + IMAGE_EXTS] + [base / shortcode]
    for c in candidates:
        found = _media_from(c)
        if found:
            return found
    return None


def _ffmpeg_frame(media: Path, out: Path, seek: float | None) -> bool:
    cmd = ["ffmpeg", "-y", "-loglevel", "error", *(["-ss", str(seek)] if seek else []), "-i", str(media),
           "-frames:v", "1", "-vf", f"scale={THUMB_WIDTH}:-2", "-q:v", "5", str(out)]
    subprocess.run(cmd, check=True, timeout=60, capture_output=True)
    return out.is_file() and out.stat().st_size > 0


def make_thumb(media: Path, out: Path) -> bool:
    """One 360px-wide JPEG: the frame at ~1 s of a video (frame 0 if shorter), or the image itself."""
    tmp = out.with_suffix(".tmp.jpg")
    try:
        if media.suffix.lower() in VIDEO_EXTS:
            ok = _ffmpeg_frame(media, tmp, THUMB_SECOND) or _ffmpeg_frame(media, tmp, None)
        else:
            ok = _ffmpeg_frame(media, tmp, None)
        if not ok:
            raise OSError(f"ffmpeg wrote no frame for {media}")
        tmp.replace(out)
        return True
    except (subprocess.SubprocessError, OSError):
        tmp.unlink(missing_ok=True)
        return False


def make_thumbs(db: WMVDB, video_dirs: list[Path], out_dir: Path) -> dict:
    """One <shortcode>.jpg per imported reel (existing files are kept). Needs ffmpeg."""
    if shutil.which("ffmpeg") is None:
        return {"error": "ffmpeg not found on PATH", "made": 0, "skipped": 0, "missing": []}
    out_dir.mkdir(parents=True, exist_ok=True)
    made, skipped, missing, failed = 0, 0, [], []
    for row in _reel_rows(db):
        meta = json.loads(row["meta_json"] or "{}")
        code = meta.get("shortcode") or ""
        out = out_dir / f"{code}.jpg"
        if not THUMB_RE.match(out.name):
            continue
        if out.is_file():
            skipped += 1
            continue
        media = find_media(code, meta.get("local_path"), video_dirs)
        if media is None:
            missing.append(code)
        elif make_thumb(media, out):
            made += 1
        else:
            failed.append(code)
    return {"made": made, "skipped": skipped, "missing": missing, "failed": failed, "out": str(out_dir)}
