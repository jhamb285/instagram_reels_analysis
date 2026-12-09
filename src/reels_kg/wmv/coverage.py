"""Library coverage: what exists on disk or on the wall but is not tracked as a content piece, and the other way round.

Four lists, each reported and never hidden:
  videos_without_piece      catalogue videos that are on the wall (file present) with no piece or idea
  carousels_without_piece   rendered carousels (id, city) with no piece
  pieces_missing_file       pieces whose video file or carousel render is not on disk
  made_without_script       ideas at stage made (or posted) that have no script
"""
from __future__ import annotations

from . import config, ideas_store, library, store
from .db import WMVDB

LISTS = ("videos_without_piece", "carousels_without_piece", "pieces_missing_file", "made_without_script")


def _present_videos() -> set[str]:
    base = config.WMV_LIBRARY_DIR
    return {p.name for p in base.glob("*.mp4")} if base.is_dir() else set()


def _recorded(db: WMVDB, kind: str) -> set[tuple[str, str]]:
    return {(r["key"], r["city"]) for r in db.conn.execute("SELECT key, city FROM idea_outputs WHERE kind=?", (kind,))}


def _videos_without_piece(db: WMVDB) -> list[dict]:
    have = {key for key, _ in _recorded(db, "video")}
    present = _present_videos()
    return [{"file": i["file"], "concept": i["concept"], "kind": i["kind"]}
            for i in library.catalog()["items"] if i["file"] in present and i["file"] not in have]


def _carousels_without_piece(db: WMVDB) -> list[dict]:
    have = {(cid, city) for cid, city in _recorded(db, "carousel")}
    out = []
    for cid, entry in sorted(library.carousels().items()):
        for city, data in entry["cities"].items():
            if data.get("styles") and (cid, city) not in have:
                out.append({"id": cid, "city": city})
    return out


def _missing_files(db: WMVDB) -> list[dict]:
    rendered = library.carousels()
    out = []
    for row in db.conn.execute("SELECT o.idea_id, o.kind, o.key, o.city, o.seq, "
                               "json_extract(n.meta_json, '$.number') AS idea_number FROM idea_outputs o "
                               "JOIN nodes n ON n.id=o.idea_id ORDER BY o.idea_id, o.id"):
        if row["kind"] == "video":
            missing = library.video_path(row["key"]) is None
        else:
            city = (rendered.get(row["key"]) or {}).get("cities", {}).get(row["city"]) or {}
            missing = not city.get("styles")
        if missing:
            number = row["idea_number"] if isinstance(row["idea_number"], int) else None
            out.append({"kind": row["kind"], "key": row["key"], "city": row["city"], "idea_id": row["idea_id"],
                        "code": ideas_store.piece_code(number, row["seq"])})
    return out


def _made_without_script(db: WMVDB) -> list[dict]:
    scripted = {r["idea_id"] for r in db.conn.execute("SELECT DISTINCT idea_id FROM scripts WHERE idea_id IS NOT NULL")}
    return [{"id": i["id"], "code": i["code"], "title": i["title"], "stage": i["stage"]}
            for i in ideas_store.list_ideas(db, limit=10_000)
            if i["stage"] in ("made", "posted") and i["id"] not in scripted]


def check(db: WMVDB) -> dict:
    """The four lists plus `counts` for each (what GET /api/library/coverage returns)."""
    store.ensure_schema(db)
    found = {"videos_without_piece": _videos_without_piece(db), "carousels_without_piece": _carousels_without_piece(db),
             "pieces_missing_file": _missing_files(db), "made_without_script": _made_without_script(db)}
    return {"counts": {name: len(found[name]) for name in LISTS}, **found}
