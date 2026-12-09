"""Script review: approve / reject / regenerate.

Every action writes a feedback row (target_kind='script'). Approve and reject also write
`picked` / `rejected` edges from the script node to everything it was built from (structure,
idea, angle, persona, style), which the idea engine's feedback scoring can learn from; an
approved script's picked hook becomes a saved `hook` node.
"""
from __future__ import annotations

from . import ideas_store, jobs, store
from .db import WMVDB

INPUT_EDGE_TYPES = ("derived_from", "exemplifies", "targets_persona", "rendered_in")


class ReviewError(ValueError):
    pass


def _input_nodes(db: WMVDB, node_id: int | None) -> list[int]:
    if not node_id:
        return []
    marks = ",".join("?" * len(INPUT_EDGE_TYPES))
    rows = db.conn.execute(f"SELECT DISTINCT dst FROM edges WHERE src=? AND type IN ({marks})",
                           (node_id, *INPUT_EDGE_TYPES)).fetchall()
    return [int(r["dst"]) for r in rows]


def review_script(db: WMVDB, script_id: int, action: str, notes: str | None = None, hook_pick: str | None = None,
                  reason_tag: str = "", source: str = "web") -> dict:
    store.ensure_schema(db)
    if action not in store.REVIEW_ACTIONS:
        raise ReviewError(f"action must be one of {store.REVIEW_ACTIONS}")
    script = store.get_script(db, script_id, with_versions=False)
    if script is None:
        raise ReviewError(f"script {script_id} not found")
    if hook_pick is not None and hook_pick not in ("a", "b", "c"):
        raise ReviewError("hook_pick must be a, b or c")
    if action != "regenerate" and not script["draft"]:
        raise ReviewError(f"script {script_id} has no draft yet")
    db.add_feedback(script_id, action, reason_tag=reason_tag or "", notes=notes, source=source, target_kind="script")
    node_id = script.get("node_id")
    carousel = (script.get("kind") or "reel") == "carousel"
    out: dict = {"script_id": script_id, "action": action}

    if action == "approve" and carousel:  # a carousel is only marked approved: no hook node, no video export
        store.update_script(db, script_id, status="approved", review_notes=notes)
        if script.get("idea_id"):
            db.add_feedback(int(script["idea_id"]), "picked", "script_approved", notes=notes, source=source)
        out["status"] = "approved"
    elif action == "approve":
        pick = hook_pick or script.get("hook_pick") or "a"
        store.update_script(db, script_id, status="approved", review_notes=notes, hook_pick=pick)
        if node_id:
            db.set_status(node_id, "saved")
            for dst in _input_nodes(db, node_id):
                db.upsert_edge(node_id, dst, "picked", evidence=f"script {script_id} approved")
            hook = (script["draft"].get("hooks") or {}).get(pick) or {}
            if hook.get("say"):
                hook_id = db.upsert_node("hook", hook["say"], status="saved", source_file="wmv:scripts",
                                         source_anchor=f"scripts.id={script_id}#hook-{pick}",
                                         meta={"script_id": script_id, "letter": pick, "generated": True,
                                               "type": hook.get("type")})
                db.upsert_edge(node_id, hook_id, "picked", evidence=f"hook {pick} picked")
                out["hook_node_id"] = hook_id
        if script.get("idea_id"):
            db.add_feedback(int(script["idea_id"]), "picked", "script_approved", notes=notes, source=source)
        out["status"] = "approved"
    elif action == "reject":
        store.update_script(db, script_id, status="rejected", review_notes=notes)
        if node_id:
            db.set_status(node_id, "rejected")
            for dst in _input_nodes(db, node_id):
                db.upsert_edge(node_id, dst, "rejected", evidence=f"script {script_id} rejected: {reason_tag or notes or ''}"[:500])
        if script.get("idea_id"):
            db.add_feedback(int(script["idea_id"]), "rejected", reason_tag or "script_rejected", notes=notes, source=source)
        out["status"] = "rejected"
    elif carousel:
        payload = {"idea_id": script.get("idea_id"), "city": script.get("city"), "script_id": script_id,
                   "regenerate": True, "notes": notes, "created_via": source}
        queued = jobs.enqueue_carousel_script(db, payload)
        store.update_script(db, script_id, status="drafted", review_notes=notes)
        out.update(status="drafted", job_id=queued["script_job_id"])
    else:
        inputs = script.get("inputs") or {}
        if not any(inputs.get(k) for k in ("ref_id", "idea_id", "brief")):
            inputs = {"ref_id": script.get("reference_id"), "idea_id": script.get("idea_id"), "city": script.get("city")}
        payload = {**{k: v for k, v in inputs.items() if v is not None}, "script_id": script_id, "regenerate": True,
                   "previous_title": script["draft"].get("conceptTitle"), "notes": notes, "created_via": source}
        queued = jobs.enqueue_script(db, payload)
        store.update_script(db, script_id, status="drafted", review_notes=notes)
        out.update(status="drafted", job_id=queued["script_job_id"])
    if script.get("idea_id"):
        ideas_store.refresh_stage(db, int(script["idea_id"]))
    return out
