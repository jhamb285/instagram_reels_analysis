"""Script editing for the idea page: save a manual edit as a new version, duplicate as a variant, restore an old
version, and send an approved reel script to the video build.

Every change adds a version (script_versions), so nothing is lost; a carousel edit is validated with
carousel_spec, a reel edit goes through writer.normalize_manual_script and the guardrails (the report is stored and never
blocks the save). Pieces made from the script before the edit are flagged `stale`.
"""
from __future__ import annotations

import copy

from . import carousel_spec, carousel_sync, ideas_store, store, writer
from .db import WMVDB
from .guardrails import run_script_guardrails


class ScriptOpError(ValueError):
    """A refused script operation; `status` is the HTTP code the route answers with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _script(db: WMVDB, script_id: int) -> dict:
    store.ensure_schema(db)
    script = store.get_script(db, script_id, with_versions=False)
    if script is None:
        raise ScriptOpError(f"script {script_id} not found", 404)
    script["kind"] = script.get("kind") or "reel"
    return script


def _source_context(db: WMVDB, script: dict) -> tuple[list[str], str | None, str | None]:
    """The reference's own words (hook, transcript, caption) the guardrails compare an edited reel script against."""
    ref = store.get_ref(db, int(script["reference_id"])) if script.get("reference_id") else None
    if ref is None:
        return [], None, None
    bp = ref.get("blueprint") or {}
    texts = [t for t in ((bp.get("hook") or {}).get("verbatim"), (bp.get("transcript") or {}).get("full"),
                         (ref.get("meta") or {}).get("caption")) if t]
    return texts, ref.get("creator"), (ref.get("meta") or {}).get("creator_name")


def _same_words(a: object, b: object) -> bool:
    return " ".join(str(a or "").lower().split()) == " ".join(str(b or "").lower().split())


def sync_captions(previous: list, lines: list) -> None:
    """A line's token caption belongs to the words it was written for: when a person changes `say`, drop the caption
    (the build then uses the new words). Lines are matched by their recovered number, else by position."""
    old = [ln for ln in previous if isinstance(ln, dict)]
    by_n = {(ln.get("extra") or {}).get("n"): ln for ln in old if isinstance(ln.get("extra"), dict)}
    for i, line in enumerate(lines):
        if not line.get("caption"):
            continue
        n = (line.get("extra") or {}).get("n") if isinstance(line.get("extra"), dict) else None
        before = by_n.get(n) if n is not None and n in by_n else (old[i] if i < len(old) else None)
        if before is not None and (not line.get("say") or not _same_words(before.get("say"), line.get("say"))):
            del line["caption"]


def _prepare_reel(db: WMVDB, script: dict, draft: dict) -> tuple[dict, dict]:
    try:
        content = writer.normalize_manual_script(draft, script.get("city") or "dubai")
    except writer.ScriptParseError as e:
        raise ScriptOpError(f"Not a valid reel script: {e}", 422) from e
    previous = script.get("draft") or {}
    sync_captions(previous.get("lines") or [], content["lines"])
    content["style_id"] = draft.get("style_id") or previous.get("style_id") or script.get("style_id")
    content["scene_plan"] = draft.get("scene_plan") or previous.get("scene_plan") or []
    recovered = draft.get("recovered") or previous.get("recovered")
    if isinstance(recovered, dict):  # what the finished video held stays with the script through edits
        content["recovered"] = recovered
    texts, username, full_name = _source_context(db, script)
    outcome = run_script_guardrails(content, texts, username, full_name, attempt=1)
    content["_passed"], content["_attempts"], content["_edited"] = outcome.passed, 1, True
    return content, {**outcome.report, "history": [], "edited": True}


def _prepare_carousel(db: WMVDB, script: dict, draft: dict) -> tuple[dict, dict]:
    if not isinstance(draft, dict) or not isinstance(draft.get("slides"), list):
        raise ScriptOpError("A carousel draft needs a slides list", 422)
    spec = dict(draft)
    previous_id = (script.get("draft") or {}).get("id")
    if isinstance(previous_id, str) and carousel_sync.STUDIO_ID_RE.match(previous_id):
        spec["id"] = previous_id
    spec = carousel_sync.ensure_spec_ids(db, script["id"], spec, script.get("city"))
    return spec, {**carousel_spec.report(spec, script.get("city")), "edited": True}


def _prepare(db: WMVDB, script: dict, draft: dict) -> tuple[dict, dict]:
    return (_prepare_carousel if script["kind"] == "carousel" else _prepare_reel)(db, script, draft)


def _finish(db: WMVDB, script: dict, draft: dict, report: dict, note: str | None, label: str | None = None,
            style_id: str | None = None) -> dict:
    """Add the version, set the label, flag the stale pieces, refresh the idea's stage."""
    if note:
        report = {**report, "note": note}
    style = style_id if style_id is not None else (draft.get("style_id") if script["kind"] == "reel" else None)
    version = store.add_script_version(db, script["id"], draft, report, style or script.get("style_id"), status="in_review")
    if label is not None:
        db.conn.execute("UPDATE scripts SET label=? WHERE id=?", (label.strip() or None, script["id"]))
        db.conn.commit()
    stale = ideas_store.mark_outputs_stale(db, script["id"])
    if script.get("idea_id"):
        ideas_store.refresh_stage(db, int(script["idea_id"]))
    return {"script_id": script["id"], "version": version, "status": "in_review", "kind": script["kind"],
            "guardrail_report": report, "stale_outputs": stale, "draft": draft}


def save_edit(db: WMVDB, script_id: int, draft: dict, label: str | None = None, note: str | None = None) -> dict:
    """A manual edit as a new version. Status goes to in_review (an approved script must be approved again)."""
    script = _script(db, script_id)
    content, report = _prepare(db, script, draft)
    return _finish(db, script, content, report, note, label)


def duplicate(db: WMVDB, script_id: int, label: str, city: str | None = None) -> dict:
    """A variant of a script for the same idea: copies the latest draft into a new script row (carousels get their
    own studio id, so both show up in the studio)."""
    script = _script(db, script_id)
    if not script["draft"]:
        raise ScriptOpError(f"script {script_id} has no draft yet to copy", 409)
    if city is not None and city not in carousel_spec.CITIES:
        raise ScriptOpError("city must be dubai or bangalore", 422)
    new_city = city or script.get("city")
    draft = copy.deepcopy(script["draft"])
    if script["kind"] == "carousel":
        draft["id"] = carousel_sync.variant_id(db, str(draft.get("id") or ""), label or "variant")
        draft["city"] = new_city
    new_id = store.create_script(db, script["origin"], reference_id=script.get("reference_id"),
                                 idea_id=script.get("idea_id"), city=new_city, created_via=script.get("created_via") or "web",
                                 inputs=script.get("inputs") or {}, kind=script["kind"], label=label or "variant")
    report = (carousel_spec.report(draft, new_city) if script["kind"] == "carousel" else {}) | {"duplicated_from": script_id}
    store.add_script_version(db, new_id, draft, report, script.get("style_id"), status="in_review")
    if script.get("idea_id"):
        ideas_store.refresh_stage(db, int(script["idea_id"]))
    return {"script_id": new_id, "kind": script["kind"], "city": new_city, "label": label or "variant",
            "studio_id": draft.get("id") if script["kind"] == "carousel" else None, "status": "in_review"}


def restore(db: WMVDB, script_id: int, version: int) -> dict:
    """Add a new version equal to an old one (history is never rewritten)."""
    script = _script(db, script_id)
    stored = store.get_script(db, script_id)["versions"]  # type: ignore[index]
    old = next((v for v in stored if v["version"] == version), None)
    if old is None:
        raise ScriptOpError(f"script {script_id} has no version {version}", 404)
    report = {**(old["guardrail_report"] or {}), "restored_from": version}
    return _finish(db, script, copy.deepcopy(old["draft"]), report, None)


def send_to_build(db: WMVDB, script_id: int, style_id: str | None = None, hook_pick: str | None = None,
                  source: str = "web") -> dict:
    """Pick the visual style and approve a reel script, so it appears in /api/exports for the video build."""
    from .export import ExportError, export_script
    from .review import ReviewError, review_script
    from .styles import catalogue_json

    script = _script(db, script_id)
    if script["kind"] != "reel":
        raise ScriptOpError("Only reel scripts are sent to the video build", 400)
    if not script["draft"]:
        raise ScriptOpError(f"script {script_id} has no draft yet", 409)
    if style_id is not None and style_id not in {s["id"] for s in catalogue_json()}:
        raise ScriptOpError(f"Unknown style {style_id!r}", 400)
    if style_id and style_id != (script["draft"].get("style_id") or script.get("style_id")):
        draft = {**script["draft"], "style_id": style_id}
        store.add_script_version(db, script_id, draft, {"style_changed": style_id}, style_id, status=script["status"])
    try:
        review_script(db, script_id, "approve", hook_pick=hook_pick, source=source)
        exported = export_script(db, script_id)
    except (ReviewError, ExportError) as e:
        raise ScriptOpError(str(e), 400) from e
    after = store.get_script(db, script_id, with_versions=False) or {}
    return {"script_id": script_id, "status": after.get("status"), "key": exported["key"],
            "style_id": after.get("style_id"), "hook_pick": after.get("hook_pick")}


def idea_of(db: WMVDB, script_id: int) -> dict:
    return {"idea_id": _script(db, script_id).get("idea_id")}

