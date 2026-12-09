"""Saved reels page: the imported `reel` nodes, their thumbnails, and links Kronus never analysed.
Every card, pending link and detail carries `can_make_idea`: true for a video link the copier can take and for any
post or reel whose analysis is stored (an idea is then written from that analysis, no download).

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
from typing import Any, Iterable, NamedTuple

from . import config, reel_groups, reel_skills, reel_use_tags, store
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
    db.conn.executescript(reel_use_tags.SCHEMA)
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


def _analysed(meta: dict) -> bool:
    from .idea_jobs import has_analysis

    return has_analysis(meta)


def can_make_idea(copy: dict, analysed: bool) -> bool:
    """An idea can be made from a reel when the copier can take it (video link) or its analysis is stored (posts too)."""
    return bool(copy["supported"] or analysed)


# ── Ideas made from a reel (Reels page: "Ideas from this reel") ──

def ideas_from_reels(db: WMVDB) -> tuple[dict[int, list[dict]], dict[int, list[dict]]]:
    """({reel node id: [idea]}, {ref id: [idea]}). An idea belongs to a reel node by a derived_from edge idea -> reel,
    or by meta.ref_id of a ref whose reel_node_id is that node; the ref map serves links with no node yet.
    Each idea: {id, code, title, stage, outputs: [{kind, key, code}]} (made content is numbered 17.2: idea number, then the piece's place under it)."""
    from . import ideas_store

    ideas_store.ensure(db)
    marks = ",".join("?" * len(ideas_store.FEATURE_SOURCES))
    rows = {r["id"]: r for r in db.conn.execute(
        f"SELECT id, title, meta_json FROM nodes WHERE type='idea' AND status != 'rejected' "
        f"AND source_file IN ({marks})", ideas_store.FEATURE_SOURCES)}
    outputs: dict[int, list[dict]] = {}
    for o in ideas_store.list_outputs(db):
        mine = outputs.setdefault(o["idea_id"], [])
        if not any(m["code"] == o["code"] for m in mine):  # designs of one piece share its number
            mine.append({"kind": o["kind"], "key": o["key"], "code": o["code"], "legacy_code": o["legacy_code"]})
    ref_node = {r["id"]: (json.loads(r["meta_json"] or "{}")).get("reel_node_id")
                for r in db.conn.execute("SELECT id, meta_json FROM refs")}
    by_node: dict[int, dict[int, dict]] = {}
    by_ref: dict[int, dict[int, dict]] = {}
    summary: dict[int, dict] = {}
    for idea_id, row in rows.items():
        meta = json.loads(row["meta_json"] or "{}")
        number = meta.get("number") if isinstance(meta.get("number"), int) else None
        summary[idea_id] = {"id": idea_id, "code": ideas_store.code_for(number), "title": row["title"],
                            "stage": meta.get("stage") if meta.get("stage") in ideas_store.STAGES else "idea",
                            "outputs": [o for o in outputs.get(idea_id, []) if o["code"]]}
        ref_id = meta.get("ref_id")
        if isinstance(ref_id, int):
            by_ref.setdefault(ref_id, {})[idea_id] = summary[idea_id]
            node = ref_node.get(ref_id)
            if isinstance(node, int):
                by_node.setdefault(node, {})[idea_id] = summary[idea_id]
    for e in db.conn.execute("SELECT src, dst FROM edges WHERE type='derived_from'"):
        if e["src"] in summary:
            by_node.setdefault(e["dst"], {})[e["src"]] = summary[e["src"]]

    def ordered(group: dict[int, dict]) -> list[dict]:
        return sorted(group.values(), key=lambda i: i["code"] or "~")
    return ({k: ordered(v) for k, v in by_node.items()}, {k: ordered(v) for k, v in by_ref.items()})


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


class _Tagging(NamedTuple):
    """What the use tag needs for every card: tags set on the page and the viral finder's finds."""
    set_by_hand: dict[str, str]
    viral: dict[str, dict]


def _tagging(db: WMVDB) -> _Tagging:
    return _Tagging(reel_use_tags.overrides(db), reel_use_tags.viral_finds(db))


def _card(row: Any, refs: dict[str, dict], refs_by_code: dict[str, dict],
          made: dict[int, list[dict]] | None = None, tagging: _Tagging | None = None) -> dict:
    meta = json.loads(row["meta_json"] or "{}")
    shortcode = meta.get("shortcode")
    post_type = meta.get("post_type") or "reel"
    rating = meta.get("hook_rating")
    search = " ".join(str(x) for x in (
        row["title"], meta.get("display_name"), meta.get("hook_text"), meta.get("hook_description"),
        meta.get("category"), meta.get("summary"), meta.get("topic"), meta.get("niche"),
        meta.get("target_audience"), shortcode, *(e.get("name", "") for e in meta.get("entities") or []),
    ) if x).lower()
    copy = _copy_state(meta.get("url"), post_type, refs, refs_by_code)
    placement = reel_groups.place(shortcode, search)
    group_label = reel_groups.labels()[placement.group]
    tagging = tagging or _Tagging({}, {})
    viral = tagging.viral.get(shortcode or "")
    tag = reel_use_tags.resolve(shortcode, placement.group, tagging.set_by_hand, viral is not None)
    use_label = reel_use_tags.labels()[tag.use]
    skills = reel_skills.for_reel(shortcode)
    search = f"{search} {' '.join(s['name'] for s in skills)}"
    return {
        "skills": skills,
        "use": tag.use, "use_label": use_label, "use_source": tag.source, "viral": viral,
        "id": row["id"], "title": pretty_title(meta.get("display_name", ""), row["title"]),
        "group": placement.group, "group_label": group_label, "also_groups": list(placement.also),
        "url": meta.get("url"), "shortcode": shortcode, "post_type": post_type,
        "saved_at": meta.get("saved_at") or row["created_at"], "category": meta.get("category") or "",
        "hook_rating": rating if isinstance(rating, (int, float)) and rating > 0 else None, "hook_text": meta.get("hook_text") or row["body"] or "",
        "summary": meta.get("summary", ""), "topic": meta.get("topic", ""),
        "duration_seconds": meta.get("duration_seconds"), "image_count": meta.get("image_count") or 0,
        "thumb": thumb_url(shortcode),
        "copy": copy, "can_make_idea": can_make_idea(copy, _analysed(meta)),
        "ideas": (ideas := (made or {}).get(row["id"], [])),
        **done_state(ideas),
        "_search": f"{search} {group_label.lower()} {use_label.lower()}{' viral' if viral else ''}",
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


def _has_use(card: dict, use: str) -> bool:
    return card["viral"] is not None if use == reel_use_tags.VIRAL else card["use"] == use


def _in_group(card: dict, group: str) -> bool:
    return card["group"] == group or group in card["also_groups"]


def done_state(ideas: list[dict]) -> dict:
    """A reel is done once something was made from it: an idea derived from it has at least one output
    (a Library video or a carousel). Derived from the records, so it stays right by itself.
    `done_link` is the newest piece in the Library and `done_idea` the idea it hangs on."""
    for idea in reversed(ideas):
        if idea.get("outputs"):
            return {"done": True, "done_link": f"library#{idea['outputs'][-1]['code']}", "done_idea": idea["code"]}
    return {"done": False, "done_link": "", "done_idea": ""}


def list_reels(db: WMVDB, q: str = "", category: str = "", post_type: str = "", sort: str = "newest",
               group: str = "", use: str = "", skill: str = "", done: str = "") -> dict:
    ensure_schema(db)
    refs, by_code = _refs(db)
    made, made_by_ref = ideas_from_reels(db)
    tagging = _tagging(db)
    cards = [_card(r, refs, by_code, made, tagging) for r in _reel_rows(db)]
    categories: dict[str, int] = {}
    types: dict[str, int] = {}
    for c in cards:
        if c["category"]:
            categories[c["category"]] = categories.get(c["category"], 0) + 1
        types[c["post_type"]] = types.get(c["post_type"], 0) + 1
    words = [w for w in q.lower().split() if w]
    shown = [c for c in cards if (not category or c["category"] == category)
             and (not group or _in_group(c, group)) and (not use or _has_use(c, use))
             and (not skill or any(s["name"] == skill for s in c["skills"]))
             and (not post_type or c["post_type"] == post_type) and _matches(c, words)
             and (not done or c["done"] == (done == "yes"))]
    groups = [{"name": key, "label": label, "count": sum(_in_group(c, key) for c in cards)}
              for key, label in reel_groups.labels().items()]
    uses = [{"name": key, "label": label, "count": sum(_has_use(c, key) for c in cards),
             "hint": reel_use_tags.hint(key)}
            for key, label in {reel_use_tags.VIRAL: reel_use_tags.VIRAL_LABEL, **reel_use_tags.labels()}.items()]
    shown.sort(key=lambda c: c["saved_at"] or "", reverse=True)
    if sort == "rating":
        shown.sort(key=lambda c: c["hook_rating"] if isinstance(c["hook_rating"], (int, float)) else -1,
                   reverse=True)
    for c in shown:
        c.pop("_search", None)
    reel_urls = {normalize(c["url"]) for c in cards if c["url"]}
    return {
        "reels": shown, "total": len(cards),
        "done_counts": {"yes": sum(c["done"] for c in cards), "no": sum(not c["done"] for c in cards)},
        "groups": [g for g in groups if g["count"] or g["name"] != reel_groups.UNSORTED],
        "uses": [u for u in uses if u["count"] or u["name"] != reel_use_tags.UNTAGGED],
        "skill_catalog": reel_skills.catalog({c["shortcode"] for c in cards if c["shortcode"]}),
        "categories": [{"name": k, "count": v} for k, v in sorted(categories.items(), key=lambda kv: (-kv[1], kv[0]))],
        "post_types": [{"name": k, "count": v} for k, v in sorted(types.items(), key=lambda kv: (-kv[1], kv[0]))],
        "pending": list_pending(db, refs, by_code, skip_urls=reel_urls, made_by_ref=made_by_ref),
    }


def list_pending(db: WMVDB, refs: dict[str, dict] | None = None, by_code: dict[str, dict] | None = None,
                 skip_urls: set[str] | None = None, made_by_ref: dict[int, list[dict]] | None = None) -> list[dict]:
    ensure_schema(db)
    if refs is None or by_code is None:
        refs, by_code = _refs(db)
    if made_by_ref is None:
        made_by_ref = ideas_from_reels(db)[1]
    out = []
    for r in db.conn.execute("SELECT * FROM pending_links ORDER BY id"):
        if skip_urls and r["url"] in skip_urls:  # analysed since: it is a card now
            continue
        code = r["shortcode"] or ""
        post_type = "tweet" if code.startswith("tw_") else "carousel" if "instagram.com/p/" in r["url"] else "reel"
        copy = _copy_state(r["url"], post_type, refs, by_code)
        from .idea_jobs import find_analysed_node

        analysed = find_analysed_node(db, r["url"]) is not None
        out.append({"can_make_idea": can_make_idea(copy, analysed), "analysed": analysed, "id": r["id"], "url": r["url"], "shortcode": r["shortcode"], "note": r["note"],
                    "source": r["source"], "created_at": r["created_at"], "post_type": post_type, "copy": copy,
                    "ideas": made_by_ref.get((copy["ref"] or {}).get("ref_id"), [])})
    return out


def reel_detail(db: WMVDB, node_id: int) -> dict | None:
    ensure_schema(db)
    row = db.conn.execute("SELECT * FROM nodes WHERE id=? AND type='reel'", (node_id,)).fetchone()
    if row is None:
        return None
    refs, by_code = _refs(db)
    card = _card(row, refs, by_code, ideas_from_reels(db)[0], _tagging(db))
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


def set_reel_use(db: WMVDB, node_id: int, use: str) -> dict | None:
    """Tag a saved reel from the page (empty `use` goes back to the reviewed or default tag)."""
    ensure_schema(db)
    row = db.conn.execute("SELECT meta_json FROM nodes WHERE id=? AND type='reel'", (node_id,)).fetchone()
    if row is None:
        return None
    shortcode = json.loads(row["meta_json"] or "{}").get("shortcode")
    if not shortcode:
        raise ValueError("This reel has no code to tag it by")
    reel_use_tags.set_use(db, shortcode, use)
    return reel_detail(db, node_id)


# ── Thumbnails ──

def thumb_path(name: str) -> Path | None:
    """A file in WMV_REEL_THUMBS_DIR; None if the name is odd or it escapes the dir."""
    from .library import _inside

    if not THUMB_RE.match(name) or ".." in name:
        return None
    return _inside(config.WMV_REEL_THUMBS_DIR, name)


def _images_in(folder: Path) -> list[Path]:
    """A post folder's slides in posting order (<shortcode>_1.jpg, _2.jpg, ...)."""
    def order(p: Path) -> tuple[int, str]:
        m = re.search(r"_(\d+)$", p.stem)
        return (int(m.group(1)) if m else 0, p.name)

    return sorted((p for p in folder.iterdir() if p.suffix.lower() in IMAGE_EXTS and p.is_file()), key=order)


def _first_image(folder: Path) -> Path | None:
    images = _images_in(folder)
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


# ── Reference packs: every slide of a post (or evenly spaced frames of a reel), so the look can be seen again ──
# Made on the Mac next to the thumbnails, rsynced to the server, served at /wmv/media/reel-refs/<shortcode>/<NN>.jpg.
# The idea writer, the carousel writer and the Ideas page all read them from here (see look.py).

REF_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,80}$")
REF_NAME_RE = re.compile(r"^\d{2}\.jpg$")
REF_WIDTH = 1080
REF_FRAME_WIDTH = 540
REF_MAX_SLIDES = 20
REF_FRAMES = 8


def slide_paths(shortcode: str, local_path: str | None, video_dirs: Iterable[Path]) -> list[Path]:
    """Every slide image of a post, in order: the stored list, else the <dir>/<shortcode>/ folder. Empty for a video."""
    if local_path and local_path.lstrip().startswith("["):
        try:
            listed = [Path(str(p)).expanduser() for p in json.loads(local_path)]
        except ValueError:
            listed = []
        found = [p for p in listed if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
        if found:
            return found
    folders: list[Path] = []
    if local_path and not local_path.lstrip().startswith("["):
        stored = Path(local_path).expanduser()  # a folder, or the first slide inside the post's own folder
        folders.append(stored.parent if stored.is_file() and stored.parent.name == shortcode else stored)
    folders += [Path(base).expanduser() / shortcode for base in video_dirs]
    for folder in folders:
        if folder.is_dir():
            images = _images_in(folder)
            if images:
                return images
    return []


def _video_seconds(media: Path) -> float | None:
    cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(media)]
    try:
        return float(subprocess.run(cmd, check=True, timeout=60, capture_output=True, text=True).stdout.strip())
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def _ref_frame(media: Path, out: Path, width: int, seek: float | None = None) -> bool:
    cmd = ["ffmpeg", "-y", "-loglevel", "error", *(["-ss", f"{seek:.2f}"] if seek else []), "-i", str(media),
           "-frames:v", "1", "-vf", f"scale='min({width},iw)':-2", "-q:v", "3", str(out)]
    try:
        subprocess.run(cmd, check=True, timeout=60, capture_output=True)
    except (subprocess.SubprocessError, OSError):
        return False
    return out.is_file() and out.stat().st_size > 0


def make_ref_pack(shortcode: str, local_path: str | None, video_dirs: Iterable[Path], out_dir: Path) -> int:
    """Write <out_dir>/<shortcode>/01.jpg ...: a post's slides (at most 20), or eight evenly spaced frames of a reel.
    Returns how many files were written; 0 when the pack exists already or there is no local media. Needs ffmpeg."""
    if not REF_CODE_RE.match(shortcode or ""):
        return 0
    folder = out_dir / shortcode
    if (folder / "01.jpg").is_file():
        return 0
    video_dirs = list(video_dirs)
    slides = slide_paths(shortcode, local_path, video_dirs)[:REF_MAX_SLIDES]
    media = None if slides else find_media(shortcode, local_path, video_dirs)
    if not slides and (media is None or media.suffix.lower() not in VIDEO_EXTS + IMAGE_EXTS):
        return 0
    tmp = out_dir / f".{shortcode}.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    made = 0
    if slides:
        made = sum(_ref_frame(src, tmp / f"{made_at:02d}.jpg", REF_WIDTH) for made_at, src in enumerate(slides, 1))
    elif media is not None and media.suffix.lower() in IMAGE_EXTS:
        made = int(_ref_frame(media, tmp / "01.jpg", REF_WIDTH))
    elif media is not None:
        seconds = _video_seconds(media) or 0.0
        times = [seconds * (i + 0.5) / REF_FRAMES for i in range(REF_FRAMES)] if seconds > 1 else [0.0]
        made = sum(_ref_frame(media, tmp / f"{n:02d}.jpg", REF_FRAME_WIDTH, t) for n, t in enumerate(times, 1))
    if not (tmp / "01.jpg").is_file():
        shutil.rmtree(tmp, ignore_errors=True)
        return 0
    shutil.rmtree(folder, ignore_errors=True)
    tmp.replace(folder)
    return made


def make_ref_packs(db: WMVDB, video_dirs: list[Path], out_dir: Path) -> dict:
    """A reference pack for every imported reel that lacks one (existing packs are kept). Needs ffmpeg."""
    if shutil.which("ffmpeg") is None:
        return {"error": "ffmpeg not found on PATH", "made": 0, "skipped": 0, "missing": []}
    out_dir.mkdir(parents=True, exist_ok=True)
    made, skipped, missing = 0, 0, []
    for row in _reel_rows(db):
        meta = json.loads(row["meta_json"] or "{}")
        code = meta.get("shortcode") or ""
        if not REF_CODE_RE.match(code):
            continue
        if (out_dir / code / "01.jpg").is_file():
            skipped += 1
        elif make_ref_pack(code, meta.get("local_path"), video_dirs, out_dir):
            made += 1
        else:
            missing.append(code)
    return {"made": made, "skipped": skipped, "missing": missing, "out": str(out_dir)}


def ref_files(shortcode: str | None) -> list[Path]:
    """The reference pack's pictures on this machine, in order (empty when there is none)."""
    if not shortcode or not REF_CODE_RE.match(shortcode):
        return []
    folder = config.WMV_REEL_REFS_DIR / shortcode
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and REF_NAME_RE.match(p.name))


def ref_urls(shortcode: str | None) -> list[str]:
    return [f"media/reel-refs/{shortcode}/{p.name}" for p in ref_files(shortcode)]


def ref_path(shortcode: str, name: str) -> Path | None:
    """One file of a reference pack; None if either name is odd or the file is missing."""
    if not REF_CODE_RE.match(shortcode) or not REF_NAME_RE.match(name):
        return None
    root = config.WMV_REEL_REFS_DIR.resolve()
    path = (root / shortcode / name).resolve()  # resolved, so a link that points outside the pack folder is not served
    return path if path.is_file() and root in path.parents else None
