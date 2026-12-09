"""Video build requests: the queue behind "Rebuild" and "Build" (the Mac worker's side is docs/builder-api.md).

A build request goes storyboard -> (owner approves) -> render, or storyboard -> (owner rejects) -> rollback.
A carousel made from a picture-led reference has its own build (kind `carousel`, path `match`): the Mac looks at the
reference, generates the cover and one slide, waits for approval, then generates the rest and renders the carousel.
Statuses: queued, claimed, waiting_approval, done, failed, cancelled. `build_events` holds what a notification
hook would announce (nothing is sent from here).
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from . import build_diff, carousel_spec, config, ideas_store, library, look, reels, script_timing, store
from .db import WMVDB

STEPS = ("storyboard", "render", "rollback")
KINDS = ("reel_rebuild", "reel_new", "carousel")
OPEN_STATUSES = ("queued", "claimed", "waiting_approval")
ERROR_MAX = 300
LOG_MAX = 4000
UPLOAD_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}\.(jpg|png|mp4)$")
OPTIONS = ("A", "B", "C")
LAST_SEEN_KEY = "builder_last_seen"
LAST_WORKER_KEY = "builder_last_worker"
IMAGE_CREDITS_KEY = "image_credits_left"
MATCH_PATH = "match"  # a carousel build that makes the pictures its reference needs
MATCH_DESIGN = "panel-grid"
MATCH_BOARD_KIND = "match"  # its storyboards (kind 'carousel' is the page's "Approve this look" record)


class BuildError(ValueError):
    """A refused build operation; `status` is the HTTP code the route answers with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ── small helpers ──

def _stamp(moment: datetime | None = None) -> str:
    return (moment or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _loads(raw: str | None, default: Any) -> Any:
    try:
        return json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default


def _row(db: WMVDB, build_id: int) -> sqlite3.Row:
    row = db.conn.execute("SELECT * FROM build_requests WHERE id=?", (build_id,)).fetchone()
    if row is None:
        raise BuildError(f"build {build_id} not found", 404)
    return row


def _set(db: WMVDB, build_id: int, **fields: Any) -> None:
    sets = ", ".join(f"{k}=?" for k in fields)
    db.conn.execute(f"UPDATE build_requests SET {sets}, updated_at=? WHERE id=?", [*fields.values(), _stamp(), build_id])
    db.conn.commit()


def _options(row: sqlite3.Row) -> dict:
    return _loads(row["options_json"], {})


def _set_options(db: WMVDB, row: sqlite3.Row, **extra: Any) -> None:
    _set(db, row["id"], options_json=json.dumps({**_options(row), **extra}))


def _refresh(db: WMVDB, idea_id: int) -> None:
    ideas_store.refresh_stage(db, idea_id)


def record_event(db: WMVDB, build_id: int | None, kind: str, message: str, notify: bool = True) -> None:
    """The notification hook: a row for `GET /api/builds/events`. A later step can send Telegram from here."""
    db.conn.execute("INSERT INTO build_events(build_id, kind, message, notify, created_at) VALUES(?, ?, ?, ?, ?)",
                    (build_id, kind, message[:300], int(notify), _stamp()))
    db.conn.commit()


def events_since(db: WMVDB, since: int = 0, limit: int = 100) -> list[dict]:
    rows = db.conn.execute("SELECT id, build_id, kind, message, created_at FROM build_events WHERE notify=1 AND id>? "
                           "ORDER BY id LIMIT ?", (since, limit)).fetchall()
    return [dict(r) for r in rows]


# ── the Mac builder: last seen, daily cap ──

def _meta_get(db: WMVDB, key: str) -> str | None:
    row = db.conn.execute("SELECT value FROM wmv_meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def touch_worker(db: WMVDB, worker: str = "") -> None:
    db.conn.execute("INSERT OR REPLACE INTO wmv_meta(key, value) VALUES(?, ?)", (LAST_SEEN_KEY, _stamp()))
    if worker:
        db.conn.execute("INSERT OR REPLACE INTO wmv_meta(key, value) VALUES(?, ?)", (LAST_WORKER_KEY, worker[:100]))
    db.conn.commit()


def builds_today(db: WMVDB) -> int:
    """Renders started today (UTC): a build counts when its render step is claimed; storyboard and rollback are free."""
    today = _stamp()[:10]
    return int(db.conn.execute("SELECT COUNT(*) FROM build_events WHERE kind='render_claimed' AND created_at>=?",
                               (today,)).fetchone()[0])


def _open_renders(db: WMVDB) -> int:
    """Open builds that have not started rendering yet: each will use one render."""
    return int(db.conn.execute("SELECT COUNT(*) FROM build_requests WHERE status IN ('queued','claimed','waiting_approval') "
                               "AND NOT (step='render' AND status='claimed') AND kind!='carousel' AND step!='rollback' "
                               "AND path!='direct'").fetchone()[0])


def limits(db: WMVDB) -> dict:
    return {"builds_today": builds_today(db), "cap": config.WMV_BUILD_DAILY_CAP}


def image_credits(db: WMVDB) -> float | None:
    """The image service's balance as the Mac builder last reported it (None before the first picture build)."""
    try:
        return float(_meta_get(db, IMAGE_CREDITS_KEY) or "")
    except ValueError:
        return None


def set_image_credits(db: WMVDB, left: float | None) -> None:
    if left is None or left < 0:
        return
    db.conn.execute("INSERT OR REPLACE INTO wmv_meta(key, value) VALUES(?, ?)", (IMAGE_CREDITS_KEY, f"{left:g}"))
    db.conn.commit()


def limits_view(db: WMVDB) -> dict:
    """Limits plus what the page shows: builds waiting, when the Mac builder last called, picture credits left."""
    left = image_credits(db)
    return {**limits(db), "open": _open_renders(db), "last_seen": _meta_get(db, LAST_SEEN_KEY),
            "worker": _meta_get(db, LAST_WORKER_KEY), "image_credits": left,
            "image_credits_low": left is not None and left < config.WMV_IMAGE_LOW_CREDITS,
            "image_provider": config.WMV_IMAGE_PROVIDER, "image_cap": config.WMV_IMAGE_CAP}


def _check_cap(db: WMVDB) -> None:
    used, cap = builds_today(db), config.WMV_BUILD_DAILY_CAP
    waiting = _open_renders(db)
    if used + waiting >= cap:
        raise BuildError(f"Daily build limit reached: {used} rendered today and {waiting} waiting, limit {cap}. "
                         "Try again tomorrow or cancel a waiting build.", 429)


# ── pieces and scripts ──

def _script(db: WMVDB, script_id: int) -> dict:
    script = store.get_script(db, script_id)
    if script is None:
        raise BuildError(f"script {script_id} not found", 404)
    script["kind"] = script.get("kind") or "reel"
    return script


def _version_draft(script: dict, version: int | None) -> dict:
    found = next((v for v in script["versions"] if v["version"] == version), None)
    return found["draft"] if found else {}


def latest_version(script: dict) -> int:
    return max((v["version"] for v in script["versions"]), default=0)


def _output(db: WMVDB, output_id: int) -> dict:
    row = db.conn.execute("SELECT o.*, json_extract(n.meta_json, '$.number') AS idea_number FROM idea_outputs o "
                          "JOIN nodes n ON n.id=o.idea_id WHERE o.id=?", (output_id,)).fetchone()
    if row is None:
        raise BuildError(f"piece {output_id} not found", 404)
    out = dict(row)
    out["code"] = ideas_store.piece_code(out["idea_number"] if isinstance(out["idea_number"], int) else None, out.get("seq"))
    return out


def piece_stem(key: str) -> str:
    """The finished file's name without extension and `.master` (what the worker searches for)."""
    stem = key[:-4] if key.endswith(".mp4") else key
    return stem[:-7] if stem.endswith(".master") else stem


def _piece_view(output: dict) -> dict:
    return {"code": output["code"], "key": piece_stem(output["key"]), "city": output["city"] or "dubai",
            "cut": output.get("cut") or "full", "hook_id": (output.get("hook_id") or "").upper() or None,
            "project_dir": clean_project_dir(output.get("project_dir")) or None}


DIRECT_PATH = "direct"  # render the project as it stands (after a hand edit in the editor): no AI, no storyboard


def clean_project_dir(value: object) -> str:
    """A project folder relative to wmv-hyperframes ('videos/...'), or '' when it is missing or looks wrong."""
    text = str(value or "").strip().strip("/")
    return text if build_diff.PROJECT_DIR_RE.match(text) and ".." not in text.split("/") else ""


def piece_project(db: WMVDB, output: dict) -> str:
    """Where this video's project lives: recorded on the piece, else the folder its script was recovered from."""
    own = clean_project_dir(output.get("project_dir"))
    if own or not output.get("script_id"):
        return own
    script = store.get_script(db, int(output["script_id"]))
    return build_diff.project_of((script or {}).get("draft")) if script else ""


def set_piece_project(db: WMVDB, output_id: int, project_dir: str) -> dict:
    """Record (or clear, with '') the project folder of a video piece."""
    store.ensure_schema(db)
    output = _output(db, output_id)
    if output["kind"] != "video":
        raise BuildError("Only a video has a project folder", 422)
    folder = clean_project_dir(project_dir)
    if project_dir.strip() and not folder:
        raise BuildError("project_dir must be a folder under videos/ in wmv-hyperframes", 422)
    db.conn.execute("UPDATE idea_outputs SET project_dir=? WHERE id=?", (folder or None, output_id))
    db.conn.commit()
    return {"id": output_id, "code": output["code"], "project_dir": folder}


def piece_editor_info(db: WMVDB, output_id: int) -> dict:
    """What the Mac's editor launcher needs to open one piece."""
    store.ensure_schema(db)
    output = _output(db, output_id)
    open_build = open_build_for_piece(db, output_id)
    return {"id": output_id, "code": output["code"], "kind": output["kind"], "key": output["key"],
            "city": output["city"] or "dubai", "idea_id": output["idea_id"], "script_id": output.get("script_id"),
            "project_dir": piece_project(db, output), "open_build": open_build["id"] if open_build else None}


def queue_direct(db: WMVDB, output_id: int) -> dict:
    """Queue a render of a video's project as it stands now (the owner edited it in the editor). The result is a new
    piece that replaces this one. No storyboard and no AI; it does not count against the daily limit."""
    store.ensure_schema(db)
    output = _output(db, output_id)
    if output["kind"] != "video":
        raise BuildError("Carousels render from the studio", 422)
    if not output.get("script_id"):
        raise BuildError("This piece has no script, so it cannot be rebuilt from the site", 409)
    folder = piece_project(db, output)
    if not folder:
        raise BuildError("This piece has no project folder recorded, so the editor cannot render it", 409)
    if db.conn.execute("SELECT 1 FROM idea_outputs WHERE supersedes=?", (output_id,)).fetchone():
        raise BuildError("This piece has already been replaced by a newer one; render that one", 409)
    if open_build_for_piece(db, output_id):
        raise BuildError("A build for this piece is already open", 409)
    script = _script(db, int(output["script_id"]))
    version = output.get("script_version") or latest_version(script)
    seq = ideas_store.reserve_piece_seq(db, output["idea_id"])
    code = ideas_store.piece_code(_idea_number(db, output["idea_id"]), seq)
    build_id = _insert(db, {
        "idea_id": output["idea_id"], "script_id": output["script_id"], "script_version": version, "base_version": version,
        "piece_id": output_id, "new_piece_seq": seq, "new_piece_code": code, "kind": "reel_rebuild", "step": "render",
        "path": DIRECT_PATH, "path_reason": "an edit made in the editor", "status": "queued",
        "city": output["city"] or "dubai", "changes_json": "[]", "options_json": json.dumps({"project_dir": folder})})
    _refresh(db, output["idea_id"])
    return get_build(db, build_id)


def peek_piece_code(db: WMVDB, idea_id: int) -> str:
    """The code the next piece of this idea will get (a build reserves it when it is queued)."""
    row = db.conn.execute("SELECT value FROM wmv_meta WHERE key=?", (f"piece_seq_{idea_id}",)).fetchone()
    top = db.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM idea_outputs WHERE idea_id=?", (idea_id,)).fetchone()[0]
    seq = max(int(row[0]) if row else 1, int(top) + 1, 1)
    number = db.conn.execute("SELECT json_extract(meta_json, '$.number') FROM nodes WHERE id=?", (idea_id,)).fetchone()
    return ideas_store.piece_code(number[0] if number and isinstance(number[0], int) else None, seq)


def _idea_number(db: WMVDB, idea_id: int) -> int | None:
    row = db.conn.execute("SELECT json_extract(meta_json, '$.number') FROM nodes WHERE id=?", (idea_id,)).fetchone()
    return row[0] if row and isinstance(row[0], int) else None


# ── the rebuild plan (what would change, which path) ──

def rebuild_plan(db: WMVDB, output: dict, script: dict) -> dict:
    """The diff between the script version the piece was built from and the latest, scoped to the piece, plus the path."""
    base, latest = output.get("script_version"), latest_version(script)
    old, new = _version_draft(script, base), _version_draft(script, latest)
    diff = build_diff.scope_to_piece(build_diff.diff_drafts(old, new), output.get("cut") or "full", output.get("hook_id") or "")
    path, reason = build_diff.choose_path(new, script.get("build_key"), diff)
    return {"diff": diff, "path": path, "path_reason": reason, "base_version": base, "latest_version": latest,
            "texts": build_diff.describe_diff(diff)}


def _check_rebuild(db: WMVDB, output: dict, script_id: int) -> dict:
    if output["kind"] != "video":
        raise BuildError("Carousels render from the studio", 422)
    script = _script(db, script_id)
    if script["kind"] != "reel" or script.get("idea_id") != output["idea_id"]:
        raise BuildError("That script does not belong to this piece's idea", 422)
    if output.get("script_id") not in (None, script_id):
        raise BuildError("This piece was made from a different script", 409)
    if output.get("script_version") is None:
        raise BuildError("This piece does not know which script version it was built from", 409)
    newer = db.conn.execute("SELECT 1 FROM idea_outputs WHERE supersedes=?", (output["id"],)).fetchone()
    if newer:
        raise BuildError("This piece has already been replaced by a newer one; rebuild that one", 409)
    if open_build_for_piece(db, output["id"]):
        raise BuildError("A build for this piece is already open", 409)
    return script


def open_build_for_piece(db: WMVDB, output_id: int) -> sqlite3.Row | None:
    return db.conn.execute("SELECT * FROM build_requests WHERE piece_id=? AND status IN ('queued','claimed','waiting_approval') "
                           "ORDER BY id DESC LIMIT 1", (output_id,)).fetchone()


def _insert(db: WMVDB, values: dict) -> int:
    cols = ", ".join(values)
    cur = db.conn.execute(f"INSERT INTO build_requests({cols}, created_at, updated_at) VALUES({', '.join('?' * len(values))}, ?, ?)",
                          [*values.values(), _stamp(), _stamp()])
    db.conn.commit()
    return int(cur.lastrowid)  # type: ignore[arg-type]


def queue_rebuild(db: WMVDB, output_id: int, script_id: int) -> dict:
    """Queue a rebuild of one video piece from its script version to the script's latest. Raises BuildError."""
    store.ensure_schema(db)
    output = _output(db, output_id)
    script = _check_rebuild(db, output, script_id)
    plan = rebuild_plan(db, output, script)
    if plan["diff"].empty:
        raise BuildError("Nothing changed in the script since this piece was built", 409)
    _check_cap(db)
    seq = ideas_store.reserve_piece_seq(db, output["idea_id"])
    code = ideas_store.piece_code(_idea_number(db, output["idea_id"]), seq)
    build_id = _insert(db, {
        "idea_id": output["idea_id"], "script_id": script_id, "script_version": plan["latest_version"],
        "base_version": plan["base_version"], "piece_id": output_id, "new_piece_seq": seq, "new_piece_code": code,
        "kind": "reel_rebuild", "step": "storyboard", "path": plan["path"], "path_reason": plan["path_reason"],
        "status": "queued", "city": output["city"] or "dubai", "changes_json": json.dumps(plan["diff"].changes),
        "options_json": json.dumps({"structure": plan["diff"].as_dict()})})
    _refresh(db, output["idea_id"])
    return get_build(db, build_id)


REFERENCE_STYLE = "reference"  # the "Match the reference reel" look: not in styles.yaml, so the style picker never picks it


def reference_reel(db: WMVDB, idea_id: int) -> dict | None:
    """The reel an idea was made from ({shortcode, url, thumb, duration_s}), or None when it has none."""
    from . import idea_service  # late: idea_service imports builds

    idea = ideas_store.get_idea(db, idea_id)
    if not idea:
        return None
    source = idea_service._source_detail(db, idea.get("source"), idea.get("ref_id")) or {}  # noqa: SLF001
    node = source.get("reel_node") or {}
    if not node.get("shortcode"):
        return None
    row = db.get_node(node["id"])
    meta = _loads(row["meta_json"], {}) if row is not None else {}
    duration = meta.get("duration_seconds") or (source.get("blueprint") or {}).get("duration_seconds")
    return {"shortcode": node["shortcode"], "url": node.get("url"), "thumb": node.get("thumb"),
            "duration_s": round(float(duration), 2) if duration else None}


def check_reference(db: WMVDB, script_id: int) -> None:
    """Raises BuildError (400) when the script's idea has no source reel to match."""
    idea_id = _script(db, script_id).get("idea_id")
    if not idea_id or reference_reel(db, int(idea_id)) is None:
        raise BuildError("This idea was not made from a reel, so there is no reference to match", 400)


def queue_new_reel(db: WMVDB, script_id: int, hook: str | None, city: str, style: str | None) -> dict:
    """Queue a brand new reel (path ai) from an approved script. Raises BuildError."""
    store.ensure_schema(db)
    script = _script(db, script_id)
    if script["kind"] != "reel" or not script.get("idea_id"):
        raise BuildError("Only reel scripts of an idea can be built", 400)
    if style == REFERENCE_STYLE:
        check_reference(db, script_id)
    if script["status"] not in ("approved", "exported"):
        raise BuildError("Approve the script before building it", 409)
    if db.conn.execute("SELECT 1 FROM build_requests WHERE script_id=? AND kind='reel_new' AND status IN "
                       "('queued','claimed','waiting_approval')", (script_id,)).fetchone():
        raise BuildError("A build for this script is already open", 409)
    _check_cap(db)
    idea_id = int(script["idea_id"])
    seq = ideas_store.reserve_piece_seq(db, idea_id)
    code = ideas_store.piece_code(_idea_number(db, idea_id), seq)
    build_id = _insert(db, {
        "idea_id": idea_id, "script_id": script_id, "script_version": latest_version(script), "piece_id": None,
        "new_piece_seq": seq, "new_piece_code": code, "kind": "reel_new", "step": "storyboard", "path": "ai",
        "path_reason": "a new video", "status": "queued", "city": city,
        "options_json": json.dumps({"hook": (hook or script.get("hook_pick") or "a").upper(), "style": style or script.get("style_id") or ""})})
    _refresh(db, idea_id)
    return get_build(db, build_id)


# ── carousels made from a picture-led reference ──

def match_plan(db: WMVDB, script: dict) -> dict | None:
    """What a picture build of this carousel script would make: {studio_id, city, ref, pictures, slides}. None when the
    script is not a matched carousel with pictures to generate."""
    spec = script.get("draft") or {}
    if script.get("kind") != "carousel" or not carousel_spec.is_matched(spec):
        return None
    briefs = spec["match"].get("pictures")
    if not isinstance(briefs, dict) or not briefs:
        return None
    return {"studio_id": str(spec.get("id") or ""), "city": spec.get("city") or script.get("city") or "dubai",
            "ref": str(spec["match"].get("ref") or ""), "pictures": len(briefs),
            "slides": len(spec.get("slides") or []), "credits": len(briefs) * 2}


def queue_carousel_match(db: WMVDB, script_id: int) -> dict:
    """Queue the picture build of a matched carousel script. Raises BuildError."""
    store.ensure_schema(db)
    script = _script(db, script_id)
    if script["kind"] != "carousel" or not script.get("idea_id"):
        raise BuildError("Only a carousel script of an idea can have its pictures made", 400)
    plan = match_plan(db, script)
    if plan is None:
        raise BuildError("This carousel has no pictures to make: its script is not a picture-led match of a reference", 400)
    if not carousel_spec.ID_RE.match(plan["studio_id"]) or plan["city"] not in carousel_spec.CITIES:
        raise BuildError("The script's id or city is not usable; write the script again", 409)
    if plan["pictures"] > config.WMV_IMAGE_CAP:
        raise BuildError(f"The script asks for {plan['pictures']} pictures; the limit is {config.WMV_IMAGE_CAP}", 409)
    if db.conn.execute("SELECT 1 FROM build_requests WHERE script_id=? AND kind='carousel' AND status IN "
                       "('queued','claimed','waiting_approval')", (script_id,)).fetchone():
        raise BuildError("A picture build for this script is already open", 409)
    idea_id = int(script["idea_id"])
    build_id = _insert(db, {
        "idea_id": idea_id, "script_id": script_id, "script_version": latest_version(script), "piece_id": None,
        "kind": "carousel", "step": "storyboard", "path": MATCH_PATH, "path_reason": "pictures made to match the reference",
        "status": "queued", "city": plan["city"],
        "options_json": json.dumps({"design": MATCH_DESIGN, "studio_id": plan["studio_id"], "pictures": plan["pictures"]})})
    _refresh(db, idea_id)
    return get_build(db, build_id)


def _reference_pack(db: WMVDB, idea_id: int) -> dict | None:
    """The reference as a carousel build needs it: shortcode, link, how many pictures the pack holds, the look sheet."""
    ref = reference_reel(db, idea_id)
    if ref is None:
        return None
    sheet, _code = look.for_idea(db, idea_id)
    return {"shortcode": ref["shortcode"], "url": ref.get("url"), "duration_s": ref.get("duration_s"),
            "pictures": len(reels.ref_files(ref["shortcode"])), "look": sheet}


def _carousel_payload(db: WMVDB, row: sqlite3.Row, script: dict, draft: dict, base: dict) -> dict:
    opts = _options(row)
    return {**base, "piece": None, "previous_draft": None, "changes": [],
            "script": {"id": row["script_id"], "version": row["script_version"], "kind": "carousel",
                       "studio_id": opts.get("studio_id") or draft.get("id"), "build_key": None, "project_dir": None,
                       "spec": draft},
            "carousel": {"city": row["city"], "design": opts.get("design") or MATCH_DESIGN, "round": row["rounds"],
                         "rejections": opts.get("rejections", [])},
            "reference": _reference_pack(db, row["idea_id"]),
            "images": {"provider": config.WMV_IMAGE_PROVIDER, "cap": config.WMV_IMAGE_CAP}}


def register_carousel(db: WMVDB, build_id: int, studio_id: str, city: str, design: str,
                      credits_left: float | None = None) -> dict:
    """The rendered carousel (already uploaded through the carousel worker's routes) becomes a piece of the idea."""
    from . import carousel_studio

    row = touch_claimed(db, build_id)
    if row["kind"] != "carousel" or row["step"] != "render":
        raise BuildError("A carousel is only registered in the render step of a carousel build", 409)
    set_image_credits(db, credits_left)
    opts = _options(row)
    if studio_id != opts.get("studio_id") or city != row["city"]:
        raise BuildError("That is not the carousel this build is for", 409)
    try:
        state = carousel_studio.pair_state(studio_id, city, design, db)
    except carousel_studio.StudioError as e:
        raise BuildError(str(e), 409) from e
    if not state["rendered"]:
        raise BuildError("Upload the rendered slides before registering the carousel", 409)
    out = carousel_studio.record_output(db, {"script_id": studio_id, "city": city, "design": design, "motion": "none"})
    if out is None:
        raise BuildError("The carousel's script is not linked to an idea", 409)
    _set_options(db, _row(db, build_id), output_id=out["id"], design=design)
    _refresh(db, row["idea_id"])
    return {"piece_code": out.get("code")}


# ── stale claims ──

def sweep_stale(db: WMVDB) -> int:
    """A claimed build with no heartbeat for the stale window goes back to the queue (same step, attempts + 1); after
    the maximum attempts it fails. A cancelled one just ends. Returns how many were touched."""
    cutoff = _stamp(datetime.now(timezone.utc) - timedelta(minutes=config.WMV_BUILD_STALE_MINUTES))
    rows = db.conn.execute("SELECT * FROM build_requests WHERE status='claimed' AND COALESCE(heartbeat_at, claimed_at, '') < ?",
                           (cutoff,)).fetchall()
    for row in rows:
        attempts = row["attempts"] + 1
        if row["cancel_requested"]:
            _end(db, row, "cancelled", error="")
        elif attempts >= config.WMV_BUILD_MAX_ATTEMPTS:
            _set(db, row["id"], attempts=attempts)
            _end(db, row, "failed", error="worker stopped answering")
        else:
            _set(db, row["id"], status="queued", worker=None, attempts=attempts, stage="requeued")
    return len(rows)


def _end(db: WMVDB, row: sqlite3.Row, status: str, error: str = "") -> None:
    _set(db, row["id"], status=status, error=error[:ERROR_MAX], worker=None)
    _refresh(db, row["idea_id"])
    if status == "failed":
        record_event(db, row["id"], "build_failed", f"Build {row['id']} failed: {error}"[:300])


# ── worker: claim, heartbeat, finish ──

def _counts_as_render(row: sqlite3.Row) -> bool:
    """Video renders made by the AI count toward the daily limit; a direct render and a carousel do not."""
    return row["step"] == "render" and row["path"] != DIRECT_PATH and row["kind"] != "carousel"


def _claimable(db: WMVDB, row: sqlite3.Row, used: int) -> bool:
    return not (_counts_as_render(row) and used >= config.WMV_BUILD_DAILY_CAP)


def claim(db: WMVDB, worker: str) -> dict | None:
    """The oldest queued build this worker may take, now claimed by it; None when nothing is ready. Render steps wait
    when today's cap is used up."""
    store.ensure_schema(db)
    touch_worker(db, worker)
    sweep_stale(db)
    used = builds_today(db)
    for row in db.conn.execute("SELECT * FROM build_requests WHERE status='queued' AND (kind!='carousel' OR path=?) "
                               "ORDER BY id", (MATCH_PATH,)).fetchall():
        if not _claimable(db, row, used):
            continue
        now = _stamp()
        won = db.conn.execute("UPDATE build_requests SET status='claimed', worker=?, claimed_at=?, heartbeat_at=?, stage='', "
                              "updated_at=? WHERE id=? AND status='queued'", (worker[:100], now, now, now, row["id"])).rowcount
        db.conn.commit()
        if not won:
            continue
        if _counts_as_render(row):  # a direct render is not an AI build, and a carousel is not a video: off the daily limit
            record_event(db, row["id"], "render_claimed", f"Build {row['id']} started rendering", notify=False)
        return claim_payload(db, _row(db, row["id"]))
    return None


def claim_payload(db: WMVDB, row: sqlite3.Row) -> dict:
    """The build as docs/builder-api.md sends it to the worker."""
    script = _script(db, row["script_id"])
    draft = _version_draft(script, row["script_version"])
    idea = db.get_node(row["idea_id"])
    meta = _loads(idea["meta_json"], {}) if idea else {}
    piece = _piece_view(_output(db, row["piece_id"])) if row["piece_id"] else None
    opts = _options(row)
    picked = db.conn.execute("SELECT option, title, note FROM storyboards WHERE build_id=? AND picked=1 ORDER BY id DESC LIMIT 1",
                             (row["id"],)).fetchone()
    if row["kind"] == "carousel":
        base = {"id": row["id"], "kind": row["kind"], "step": row["step"], "path": row["path"],
                "idea": {"id": row["idea_id"], "code": ideas_store.code_for(meta.get("number")), "title": idea["title"] if idea else ""},
                "new_piece_code": row["new_piece_code"],
                "storyboard": dict(picked) if picked and row["step"] == "render" else None, "limits": limits(db)}
        return _carousel_payload(db, row, script, draft, base)
    previous = (build_diff.worker_draft(_version_draft(script, row["base_version"])) if row["base_version"] else None)
    payload = {
        "id": row["id"], "kind": row["kind"], "step": row["step"], "path": row["path"],
        "idea": {"id": row["idea_id"], "code": ideas_store.code_for(meta.get("number")), "title": idea["title"] if idea else ""},
        "piece": piece, "new_piece_code": row["new_piece_code"],
        "script": {"id": row["script_id"], "version": row["script_version"], "kind": "reel",
                   "build_key": script.get("build_key") or None,
                   "project_dir": build_diff.project_of(draft) or clean_project_dir(opts.get("project_dir")) or None,
                   "draft": build_diff.worker_draft(draft)},
        "previous_draft": previous, "changes": _loads(row["changes_json"], []),
        "storyboard": dict(picked) if picked and row["step"] == "render" else None,
        "limits": limits(db),
    }
    if row["kind"] == "reel_new":
        payload["new_reel"] = {"city": row["city"], "hook": opts.get("hook"), "style": opts.get("style"), "round": row["rounds"],
                               "rejections": opts.get("rejections", [])}
        if opts.get("style") == REFERENCE_STYLE:
            payload["reference"] = reference_reel(db, row["idea_id"])
            payload["images"] = {"provider": config.WMV_IMAGE_PROVIDER, "cap": config.WMV_IMAGE_CAP}  # stills in the reel's style
    return payload


def heartbeat(db: WMVDB, build_id: int, stage: str, log_tail: str) -> dict:
    """409 when the build is no longer claimed (it was requeued); `cancelled` when the owner cancelled it."""
    row = _row(db, build_id)
    if row["status"] != "claimed":
        raise BuildError("This build is not claimed by you any more", 409)
    now = _stamp()
    _set(db, build_id, heartbeat_at=now, stage=stage[:120], log_tail=log_tail[-LOG_MAX:])
    touch_worker(db)
    return {"cancelled": bool(row["cancel_requested"]) and row["step"] != "rollback"}


def touch_claimed(db: WMVDB, build_id: int) -> sqlite3.Row:
    """The claimed build (409 otherwise), its heartbeat refreshed: uploads count as signs of life."""
    row = _row(db, build_id)
    if row["status"] != "claimed":
        raise BuildError("This build is not claimed by you any more", 409)
    _set(db, build_id, heartbeat_at=_stamp())
    return row


def finish(db: WMVDB, build_id: int, status: str, error: str = "") -> dict:
    row = _row(db, build_id)
    if row["status"] != "claimed":
        raise BuildError("This build is not claimed by you any more", 409)
    error = (error or "").strip().splitlines()[0][:ERROR_MAX] if (error or "").strip() else ""
    if status == "failed":
        _end(db, row, "cancelled" if row["cancel_requested"] else "failed", "" if row["cancel_requested"] else error or "build failed")
    elif status == "waiting_approval":
        _finish_storyboard(db, row)
    elif status == "done":
        _finish_done(db, row)
    else:
        raise BuildError("status must be done, failed or waiting_approval")
    return {}


def _finish_storyboard(db: WMVDB, row: sqlite3.Row) -> None:
    if row["step"] != "storyboard":
        raise BuildError("waiting_approval is only for the storyboard step", 409)
    fresh = db.conn.execute("SELECT COUNT(*) FROM storyboards WHERE build_id=? AND rejected_note IS NULL", (row["id"],)).fetchone()[0]
    if not fresh:
        raise BuildError("Upload a storyboard before waiting for approval", 409)
    _set(db, row["id"], status="waiting_approval", worker=None, stage="storyboard ready")
    what = "the carousel's first two slides" if row["kind"] == "carousel" else row["new_piece_code"] or "a new reel"
    record_event(db, row["id"], "storyboard_ready", f"Storyboard ready for {what}")
    _refresh(db, row["idea_id"])


def _finish_done(db: WMVDB, row: sqlite3.Row) -> None:
    if row["step"] == "storyboard":
        raise BuildError("A storyboard step ends with waiting_approval", 409)
    if row["step"] == "render":
        if not _options(row).get("output_id"):
            raise BuildError("Send the carousel before finishing the build" if row["kind"] == "carousel"
                             else "Send the video before finishing the build", 409)
        _set(db, row["id"], status="done", worker=None, stage="done")
        what = "The carousel" if row["kind"] == "carousel" else row["new_piece_code"]
        record_event(db, row["id"], "build_done", f"{what} is ready to review")
    else:
        final = "cancelled" if row["cancel_requested"] else "done"
        _set(db, row["id"], status=final, worker=None, stage="rolled back")
    _refresh(db, row["idea_id"])


# ── storyboards ──

def add_storyboard(db: WMVDB, build_id: int, option: str, title: str, note: str, files: list[str]) -> None:
    from . import build_files

    row = touch_claimed(db, build_id)
    if row["step"] != "storyboard":
        raise BuildError("Storyboards are only sent in the storyboard step", 409)
    if option not in OPTIONS:
        raise BuildError("option must be A, B or C")
    if not files or len(files) > 12:
        raise BuildError("Send between 1 and 12 image files")
    for name in files:
        if not name.lower().endswith((".jpg", ".png")) or not build_files.staged(build_id, name):
            raise BuildError(f"{name} was not uploaded for this build")
    same = db.conn.execute("SELECT id FROM storyboards WHERE build_id=? AND option=? AND rejected_note IS NULL",
                           (build_id, option)).fetchone()
    values = (json.dumps(files), title[:120], note[:600])
    if same:
        db.conn.execute("UPDATE storyboards SET files_json=?, title=?, note=?, picked=0, script_version=? WHERE id=?",
                        (*values, row["script_version"], same["id"]))
    else:
        board_kind = MATCH_BOARD_KIND if row["kind"] == "carousel" else "reel"
        db.conn.execute("INSERT INTO storyboards(build_id, idea_id, script_id, script_version, kind, option, files_json, title, note, "
                        "created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (build_id, row["idea_id"], row["script_id"], row["script_version"], board_kind, option, *values, _stamp()))
    db.conn.commit()


def _storyboard(db: WMVDB, build_id: int, storyboard_id: int) -> sqlite3.Row:
    found = db.conn.execute("SELECT * FROM storyboards WHERE id=? AND build_id=?", (storyboard_id, build_id)).fetchone()
    if found is None:
        raise BuildError(f"storyboard {storyboard_id} not found on build {build_id}", 404)
    return found


def approve_storyboard(db: WMVDB, build_id: int, storyboard_id: int) -> dict:
    row = _row(db, build_id)
    board = _storyboard(db, build_id, storyboard_id)
    if row["status"] != "waiting_approval" or row["step"] != "storyboard":
        raise BuildError("This build is not waiting for an approval", 409)
    if board["rejected_note"] is not None:
        raise BuildError("That storyboard was rejected", 409)
    db.conn.execute("UPDATE storyboards SET picked=(id=?) WHERE build_id=? AND rejected_note IS NULL", (storyboard_id, build_id))
    db.conn.commit()
    _set(db, build_id, status="queued", step="render", attempts=0, stage="approved", error="")
    _refresh(db, row["idea_id"])
    return get_build(db, build_id)


def reject_storyboards(db: WMVDB, build_id: int, note: str) -> dict:
    """A rebuild goes to its rollback step (the worker undoes its working changes) and ends cancelled; a new reel goes
    back to the storyboard step with the note (at most WMV_BUILD_MAX_ROUNDS rounds, then it fails)."""
    row = _row(db, build_id)
    if row["status"] != "waiting_approval" or row["step"] != "storyboard":
        raise BuildError("This build is not waiting for an approval", 409)
    note = note.strip() or "rejected"
    db.conn.execute("UPDATE storyboards SET rejected_note=?, picked=0 WHERE build_id=? AND rejected_note IS NULL", (note, build_id))
    db.conn.commit()
    if row["kind"] == "reel_rebuild":
        _set(db, build_id, status="queued", step="rollback", cancel_requested=1, attempts=0, stage="rejected",
             error=f"Rejected: {note}"[:ERROR_MAX])
    elif row["rounds"] >= config.WMV_BUILD_MAX_ROUNDS:
        _end(db, row, "failed", error=f"Storyboard rejected {row['rounds']} times: {note}")
    else:
        rejections = [*_options(row).get("rejections", []), note]
        _set_options(db, row, rejections=rejections)
        _set(db, build_id, status="queued", step="storyboard", rounds=row["rounds"] + 1, attempts=0, stage="redo", error="")
    _refresh(db, row["idea_id"])
    return get_build(db, build_id)


def cancel(db: WMVDB, build_id: int) -> dict:
    """Stop a build. A claimed one is told on its next heartbeat; a rebuild whose storyboard step ran queues its rollback."""
    row = _row(db, build_id)
    status = row["status"]
    if status not in OPEN_STATUSES:
        raise BuildError("This build has already ended", 409)
    changed_files = row["step"] == "render" or status == "waiting_approval"
    if status == "claimed":
        _set(db, build_id, cancel_requested=1)
    elif row["kind"] == "reel_rebuild" and changed_files and row["step"] != "rollback":
        _set(db, build_id, status="queued", step="rollback", cancel_requested=1, attempts=0, stage="cancelled", error="")
    elif row["step"] == "rollback":
        _set(db, build_id, cancel_requested=1)
    else:
        _end(db, row, "cancelled")
    _refresh(db, row["idea_id"])
    return get_build(db, build_id)


def retry(db: WMVDB, build_id: int) -> dict:
    row = _row(db, build_id)
    if row["status"] != "failed":
        raise BuildError("Only a failed build can be retried", 409)
    if row["kind"] != "carousel":
        _check_cap(db)
    _set(db, build_id, status="queued", step="storyboard", attempts=0, cancel_requested=0, error="", stage="retry", rounds=1)
    _set_options(db, _row(db, build_id), rejections=[])
    _refresh(db, row["idea_id"])
    return get_build(db, build_id)


# ── the video ──

def register_video(db: WMVDB, build_id: int, file: str, city: str, duration_s: float | None,
                   project_dir: str | None = None) -> dict:
    """The finished mp4 becomes a new piece in state review. The old piece stays. Idempotent for the same file."""
    from . import build_files

    row = touch_claimed(db, build_id)
    if row["step"] != "render":
        raise BuildError("A video is only sent in the render step", 409)
    done = _options(row).get("output_id")
    if done:
        existing = _output(db, done)
        if existing["key"] == file:
            return {"piece_code": existing["code"]}
        raise BuildError("This build already has a video", 409)
    if not library.VIDEO_RE.match(file) or not build_files.staged(build_id, file):
        raise BuildError(f"{file} was not uploaded for this build")
    if library.video_path(file) is not None:
        raise BuildError(f"{file} already exists in the library", 409)
    old = _output(db, row["piece_id"]) if row["piece_id"] else None
    opts = _options(row)
    build_files.install_video(build_id, file)
    out = ideas_store.add_output(
        db, row["idea_id"], "video", file, city=(old or {}).get("city") or row["city"] or city, script_id=row["script_id"],
        cut=(old or {}).get("cut") or "full", hook_id=(old or {}).get("hook_id") or (opts.get("hook") or "").upper() or None,
        script_version=row["script_version"], state="review", supersedes=old["id"] if old else None, seq=row["new_piece_seq"])
    if latest_version(_script(db, row["script_id"])) > row["script_version"]:
        db.conn.execute("UPDATE idea_outputs SET stale=1 WHERE id=?", (out["id"],))
        db.conn.commit()
    # Where the project lives, so the editor can open it later: what the worker reports, else what the old piece had.
    folder = clean_project_dir(project_dir) or clean_project_dir(opts.get("project_dir")) or (piece_project(db, old) if old else "")
    if folder:
        db.conn.execute("UPDATE idea_outputs SET project_dir=? WHERE id=?", (folder, out["id"]))
        db.conn.commit()
    _set_options(db, _row(db, build_id), output_id=out["id"], duration_s=duration_s)
    _refresh(db, row["idea_id"])
    return {"piece_code": out["code"]}


def set_piece_state(db: WMVDB, output_id: int, state: str) -> dict:
    """The owner looked at a new piece (state review) and it is fine: made."""
    output = _output(db, output_id)
    if state != "made" or output.get("state") != "review":
        raise BuildError("Only a piece in review can be marked as made", 409)
    db.conn.execute("UPDATE idea_outputs SET state='made' WHERE id=?", (output_id,))
    db.conn.commit()
    return {"id": output_id, "code": output["code"], "state": "made"}


# ── carousels: the page-flow storyboard rule ("Approve this look") ──

def approve_carousel_look(db: WMVDB, script_id: int, design: str, city: str, note: str = "") -> dict:
    """Store the owner's approval of one design for the latest version of a carousel script (no worker involved)."""
    store.ensure_schema(db)
    script = _script(db, script_id)
    if script["kind"] != "carousel" or not script.get("idea_id"):
        raise BuildError("Only carousel scripts have looks to approve", 400)
    version = latest_version(script)
    db.conn.execute("DELETE FROM storyboards WHERE kind='carousel' AND script_id=? AND script_version=?", (script_id, version))
    db.conn.execute("INSERT INTO storyboards(build_id, idea_id, script_id, script_version, kind, option, title, note, picked, created_at) "
                    "VALUES(NULL, ?, ?, ?, 'carousel', ?, ?, ?, 1, ?)",
                    (script["idea_id"], script_id, version, design[:60], city[:20], note[:300], _stamp()))
    db.conn.commit()
    _refresh(db, int(script["idea_id"]))
    return carousel_approval(db, script_id, version) or {}


def carousel_approval(db: WMVDB, script_id: int, version: int | None = None) -> dict | None:
    row = db.conn.execute("SELECT * FROM storyboards WHERE kind='carousel' AND script_id=? AND picked=1 "
                          "ORDER BY script_version DESC, id DESC LIMIT 1", (script_id,)).fetchone()
    if row is None or (version is not None and row["script_version"] != version):
        return None
    return {"id": row["id"], "design": row["option"], "city": row["title"], "script_version": row["script_version"],
            "created_at": row["created_at"]}


# ── reading ──

def _board_view(row: sqlite3.Row) -> dict:
    files = _loads(row["files_json"], [])
    return {"id": row["id"], "build_id": row["build_id"], "option": row["option"], "title": row["title"], "note": row["note"],
            "picked": bool(row["picked"]), "rejected_note": row["rejected_note"], "created_at": row["created_at"],
            "script_version": row["script_version"], "kind": row["kind"],
            "files": [{"name": n, "url": f"media/builds/{row['build_id']}/{n}"} for n in files]}


def build_view(db: WMVDB, row: sqlite3.Row) -> dict:
    boards = [_board_view(r) for r in db.conn.execute(
        "SELECT * FROM storyboards WHERE build_id=? ORDER BY id", (row["id"],)).fetchall()]
    piece = _piece_view(_output(db, row["piece_id"])) if row["piece_id"] else None
    changes = _loads(row["changes_json"], [])
    last = [ln for ln in (row["log_tail"] or "").splitlines() if ln.strip()]
    opts = _options(row)
    return {
        "id": row["id"], "idea_id": row["idea_id"], "script_id": row["script_id"], "script_version": row["script_version"],
        "base_version": row["base_version"], "piece_id": row["piece_id"], "piece": piece, "new_piece_code": row["new_piece_code"],
        "kind": row["kind"], "step": row["step"], "path": row["path"], "path_reason": row["path_reason"], "status": row["status"],
        "open": row["status"] in OPEN_STATUSES, "city": row["city"], "stage": row["stage"], "last_log": last[-1][:200] if last else "",
        "error": row["error"], "attempts": row["attempts"], "rounds": row["rounds"], "worker": row["worker"],
        "cancel_requested": bool(row["cancel_requested"]), "created_at": row["created_at"], "updated_at": row["updated_at"],
        "heartbeat_at": row["heartbeat_at"], "changes": changes, "texts": [build_diff.describe_change(c) for c in changes],
        "storyboards": boards, "output_id": opts.get("output_id"), "hook": opts.get("hook"),
        "design": opts.get("design"), "pictures": opts.get("pictures"),
        "can_cancel": row["status"] in OPEN_STATUSES and not (row["status"] == "queued" and row["step"] == "rollback"),
        "can_retry": row["status"] == "failed",
    }


def get_build(db: WMVDB, build_id: int) -> dict:
    return build_view(db, _row(db, build_id))


def list_builds(db: WMVDB, idea_id: int | None = None, status: str | None = None, limit: int = 60) -> list[dict]:
    store.ensure_schema(db)
    sweep_stale(db)
    where, params = [], []
    if idea_id is not None:
        where.append("idea_id=?")
        params.append(idea_id)
    if status:
        wanted = OPEN_STATUSES if status == "open" else (status,)
        where.append(f"status IN ({','.join('?' * len(wanted))})")
        params.extend(wanted)
    sql = "SELECT * FROM build_requests" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
    return [build_view(db, r) for r in db.conn.execute(sql, [*params, limit]).fetchall()]


# ── the idea detail ──

def annotate_idea(db: WMVDB, idea: dict) -> None:
    """Add builds, the builder line, each script's latest version and look approval, and for each piece: its open build,
    the rebuild it can offer, what replaced it and its clock (see script_timing.piece_clock)."""
    idea_id = idea["id"]
    builds = list_builds(db, idea_id=idea_id)
    idea["builds"] = builds
    idea["builder"] = limits_view(db)
    scripts: dict[int, dict] = {}
    for summary in idea["scripts"]:
        full = store.get_script(db, summary["id"])
        scripts[summary["id"]] = full or {}
        summary["latest_version"] = latest_version(full) if full else 0
        summary["approval"] = carousel_approval(db, summary["id"], summary["latest_version"]) if summary["kind"] == "carousel" else None
        summary["match"] = match_plan(db, full) if full else None  # set = "Make the pictures" is offered for this script
    by_id = {o["id"]: o for o in idea["outputs"]}
    for out in idea["outputs"]:
        _annotate_piece(db, out, by_id, scripts, builds, idea_id)


def _annotate_piece(db: WMVDB, out: dict, by_id: dict, scripts: dict, builds: list[dict], idea_id: int) -> None:
    newer = next((o for o in by_id.values() if o.get("supersedes") == out["id"]), None)
    older = by_id.get(out.get("supersedes"))
    out["replaced_by"] = newer["code"] if newer else None
    out["supersedes_code"] = older["code"] if older else None
    out["open_build"] = next((b for b in builds if b["piece_id"] == out["id"] and b["open"]), None)
    out["rebuild"] = None
    out["project_dir"] = piece_project(db, out) if out["kind"] == "video" else ""  # set = it can be opened in the editor
    out["time_offset_s"], out["hook_dur_s"], out["replaces_line_1"] = None, None, False
    script = scripts.get(out.get("script_id") or 0)
    if out["kind"] != "video" or not script:
        return
    draft = (script.get("draft") or {})
    clock = script_timing.piece_clock(draft.get("recovered"), out["key"], out.get("cut") or "full", out.get("hook_id") or "")
    out.update({k: clock[k] for k in ("time_offset_s", "hook_dur_s", "replaces_line_1")})
    base = out.get("script_version")
    if base is None or newer or base >= latest_version(script) or out["open_build"] or script["kind"] != "reel":
        return
    plan = rebuild_plan(db, out, script)
    if plan["diff"].empty:
        return
    out["rebuild"] = {"next_code": peek_piece_code(db, idea_id), "path": plan["path"], "path_reason": plan["path_reason"],
                      "texts": plan["texts"], "changes": plan["diff"].changes, "base_version": base,
                      "latest_version": plan["latest_version"]}

