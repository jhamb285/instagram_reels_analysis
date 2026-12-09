"""One in-process background worker over the SQLite `jobs` table (kinds: blueprint, profile, script,
idea_from_ref, idea_from_node, carousel_script, hooks_more, idea_breakdown).

Jobs run one at a time, oldest first. Each job records status, stage, error and cost_usd (the
estimated Gemini/Apify spend). New jobs are refused once today's total reaches
WMV_DAILY_USD_CAP, and queued jobs are failed instead of run while the cap is reached.
The worker starts from the FastAPI startup event when WMV_WORKER=1.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import config, ideas_store, store
from .db import WMVDB

log = logging.getLogger("wmv.jobs")


class CapReached(RuntimeError):
    def __init__(self, spent: float):
        super().__init__(f"WMV_DAILY_USD_CAP ${config.WMV_DAILY_USD_CAP:.2f} reached (spent today ${spent:.4f}); "
                         "raise the cap or wait until tomorrow (UTC).")
        self.spent = spent


def cap_reached(db: WMVDB) -> tuple[bool, float]:
    spent = db.spent_today_usd()
    return spent >= config.WMV_DAILY_USD_CAP, spent


def enqueue(db: WMVDB, kind: str, payload: dict, ref_id: int | None = None, script_id: int | None = None) -> int:
    store.ensure_schema(db)
    reached, spent = cap_reached(db)
    if reached:
        raise CapReached(spent)
    return store.create_job(db, kind, payload, ref_id=ref_id, script_id=script_id)


def enqueue_reel(db: WMVDB, url: str, auto_script: bool = True, city: str = "dubai",
                 created_via: str = "web", then_idea: dict | None = None) -> dict:
    """Queue a blueprint for a reel link (none when it is already blueprinted). `then_idea` ({content_type, city, ...})
    makes the blueprint job queue an `idea_from_ref` job when it finishes (result.next_job_id)."""
    from .blueprint import canonical_url

    platform, normalized, shortcode = canonical_url(url)
    store.ensure_schema(db)
    ref_id = store.upsert_ref(db, normalized, platform, meta={"shortcode": shortcode, "source": created_via,
                                                              "submitted_url": url.strip()})
    ref = store.get_ref(db, ref_id) or {}
    if ref.get("status") == "blueprinted":  # cached: no second Gemini pass
        out: dict[str, Any] = {"ref_id": ref_id, "job_id": None, "cached": True}
        if auto_script:
            out.update(enqueue_script(db, {"ref_id": ref_id, "city": city, "created_via": created_via}))
        return out
    payload = {"ref_id": ref_id, "url": normalized, "auto_script": auto_script, "city": city, "created_via": created_via}
    if then_idea:
        payload["idea_from_ref"] = then_idea
    job_id = enqueue(db, "blueprint", payload, ref_id=ref_id)
    store.update_ref(db, ref_id, status="queued", meta={"job_id": job_id})
    return {"ref_id": ref_id, "job_id": job_id, "cached": False}


def enqueue_profile(db: WMVDB, handle: str, limit: int, city: str = "dubai", created_via: str = "web") -> dict:
    from .profile import ProviderError, parse_profile_input

    ok, value = parse_profile_input(handle)
    if not ok:
        raise ProviderError(value, f"Not an Instagram profile handle or URL ({value})")
    return {"job_id": enqueue(db, "profile", {"handle": value, "limit": limit, "city": city,
                                              "created_via": created_via}), "username": value}


def _refresh_stage(db: WMVDB, idea_id: int | None) -> None:
    """A new script moves its idea from 'idea' to 'scripted' (no-op for a node that is not an idea)."""
    row = db.get_node(int(idea_id)) if idea_id else None
    if row is not None and row["type"] == "idea":
        ideas_store.refresh_stage(db, int(idea_id))


def enqueue_script(db: WMVDB, payload: dict) -> dict:
    """Create the script row first (so it is visible at once), then queue its writer job."""
    store.ensure_schema(db)
    reached, spent = cap_reached(db)
    if reached:
        raise CapReached(spent)
    script_id = payload.get("script_id")
    if not script_id:
        origin = "reference" if payload.get("ref_id") else "idea" if payload.get("idea_id") else "brief"
        inputs = {k: payload.get(k) for k in ("ref_id", "idea_id", "brief", "angle_id", "persona_id", "city")
                  if payload.get(k) is not None}
        script_id = store.create_script(db, origin, reference_id=payload.get("ref_id"), idea_id=payload.get("idea_id"),
                                        city=payload.get("city"), created_via=payload.get("created_via", "web"),
                                        inputs=inputs)
        _refresh_stage(db, payload.get("idea_id"))
    job_id = store.create_job(db, "script", {**payload, "script_id": script_id}, ref_id=payload.get("ref_id"),
                              script_id=script_id)
    return {"script_id": script_id, "script_job_id": job_id}


def enqueue_carousel_script(db: WMVDB, payload: dict) -> dict:
    """Queue a carousel_script job for an idea and city. Creates the script row (kind 'carousel') unless the payload
    already names one (a rewrite). Returns {script_id, script_job_id}."""
    store.ensure_schema(db)
    reached, spent = cap_reached(db)
    if reached:
        raise CapReached(spent)
    script_id = payload.get("script_id")
    if not script_id:
        inputs = {k: payload.get(k) for k in ("idea_id", "city") if payload.get(k) is not None}
        script_id = store.create_script(db, "idea", idea_id=payload.get("idea_id"), city=payload.get("city"),
                                        created_via=payload.get("created_via", "web"), inputs=inputs,
                                        kind="carousel", label=payload.get("label"))
        _refresh_stage(db, payload.get("idea_id"))
    job_id = store.create_job(db, "carousel_script", {**payload, "script_id": script_id}, script_id=script_id)
    return {"script_id": script_id, "script_job_id": job_id}


def enqueue_idea_from_node(db: WMVDB, payload: dict) -> int:
    """Queue an idea written from a reel node's stored analysis ({reel_node_id, content_type, city})."""
    return enqueue(db, "idea_from_node", payload)


def enqueue_hooks_more(db: WMVDB, idea_id: int, n: int = 5) -> int:
    return enqueue(db, "hooks_more", {"idea_id": idea_id, "n": n})


def enqueue_idea_breakdown(db: WMVDB, idea_id: int) -> int:
    """Queue the model to fill an idea's empty breakdown fields (pillar, emotion, format, storyline, persona, angle)."""
    return enqueue(db, "idea_breakdown", {"idea_id": idea_id})


# ── Handlers ──

def _stored_analysis_fallback(db: WMVDB, payload: dict, error: Exception) -> dict | None:
    """When a blueprint for an idea chain fails but the reel has a stored analysis node, queue idea_from_node instead.
    Returns the blueprint job's result (noting the fallback), or None when there is nothing to fall back on."""
    then = payload.get("idea_from_ref") or {}
    node_id = then.get("fallback_node_id")
    if not node_id:
        return None
    idea_job = {k: v for k, v in then.items() if k != "fallback_node_id"}
    try:
        next_id = enqueue_idea_from_node(db, {"reel_node_id": int(node_id), **idea_job})
    except CapReached:
        return None
    log.warning("wmv blueprint for ref %s failed (%s); falling back to the stored analysis of node %s",
                payload.get("ref_id"), error, node_id)
    return {"ref_id": payload.get("ref_id"), "next_job_id": next_id, "fallback": "stored analysis",
            "blueprint_error": f"{getattr(error, 'code', type(error).__name__)}: {error}"}


def _handle_blueprint(db: WMVDB, job: dict, progress: Callable[[str], None]) -> tuple[dict, float]:
    from .blueprint import run_blueprint

    payload = job["payload"]
    try:
        outcome = run_blueprint(db, int(payload["ref_id"]), progress=progress)
    except Exception as e:  # noqa: BLE001 — a stored analysis can stand in for the blueprint
        fallback = _stored_analysis_fallback(db, payload, e)
        if fallback is None:
            raise
        return fallback, float(getattr(e, "cost_usd", 0.0) or 0.0)
    result: dict[str, Any] = {"ref_id": outcome.ref_id, "structure_node_id": outcome.structure_node_id,
                              "reel_node_id": outcome.reel_node_id, "warnings": outcome.warnings, "model": outcome.model}
    if payload.get("auto_script"):
        try:
            nxt = enqueue_script(db, {"ref_id": outcome.ref_id, "city": payload.get("city", "dubai"),
                                      "created_via": payload.get("created_via", "web")})
            result.update(next_job_id=nxt["script_job_id"], script_id=nxt["script_id"])
        except CapReached as e:
            result["next_error"] = str(e)
    if payload.get("idea_from_ref"):
        try:
            then = {k: v for k, v in payload["idea_from_ref"].items() if k != "fallback_node_id"}
            result["next_job_id"] = enqueue(db, "idea_from_ref", {"ref_id": outcome.ref_id, **then}, ref_id=outcome.ref_id)
        except CapReached as e:
            result["next_error"] = str(e)
    return result, outcome.cost_usd


def _handle_profile(db: WMVDB, job: dict, progress: Callable[[str], None]) -> tuple[dict, float]:
    from .profile import outcome_json, run_profile

    payload = job["payload"]

    def queue_blueprint(ref_id: int, url: str) -> int | None:
        try:
            return enqueue(db, "blueprint", {"ref_id": ref_id, "url": url, "auto_script": False,
                                             "created_via": payload.get("created_via", "web")}, ref_id=ref_id)
        except CapReached:
            return None

    outcome = run_profile(db, payload["handle"], int(payload.get("limit") or config.WMV_PROFILE_TOP_N),
                          enqueue=queue_blueprint, progress=progress)
    return outcome_json(outcome), outcome.cost_usd


def _handle_script(db: WMVDB, job: dict, progress: Callable[[str], None]) -> tuple[dict, float]:
    from .writer import run_script_job

    result = run_script_job(db, job["payload"], progress=progress)
    return result, float(result.pop("cost_usd", 0.0))


def _handle_idea_from_ref(db: WMVDB, job: dict, progress: Callable[[str], None]) -> tuple[dict, float]:
    from .idea_jobs import run_idea_from_ref

    result = run_idea_from_ref(db, job["payload"], progress=progress)
    return result, float(result.pop("cost_usd", 0.0))


def _handle_idea_from_node(db: WMVDB, job: dict, progress: Callable[[str], None]) -> tuple[dict, float]:
    from .idea_jobs import run_idea_from_node

    result = run_idea_from_node(db, job["payload"], progress=progress)
    return result, float(result.pop("cost_usd", 0.0))


def _handle_carousel_script(db: WMVDB, job: dict, progress: Callable[[str], None]) -> tuple[dict, float]:
    from .carousel_writer import run_carousel_job

    result = run_carousel_job(db, job["payload"], progress=progress)
    return result, float(result.pop("cost_usd", 0.0))


def _handle_hooks_more(db: WMVDB, job: dict, progress: Callable[[str], None]) -> tuple[dict, float]:
    from .idea_jobs import run_hooks_more

    result = run_hooks_more(db, job["payload"], progress=progress)
    return result, float(result.pop("cost_usd", 0.0))


def _handle_idea_breakdown(db: WMVDB, job: dict, progress: Callable[[str], None]) -> tuple[dict, float]:
    from .idea_jobs import run_idea_breakdown

    result = run_idea_breakdown(db, job["payload"], progress=progress)
    return result, float(result.pop("cost_usd", 0.0))


def _handle_viral_scan(db: WMVDB, job: dict, progress: Callable[[str], None]) -> tuple[dict, float]:
    from .viral_scan import run_viral_scan

    return run_viral_scan(db, job["payload"], progress=progress)


HANDLERS: dict[str, Callable[[WMVDB, dict, Callable[[str], None]], tuple[dict, float]]] = {
    "blueprint": _handle_blueprint, "profile": _handle_profile, "script": _handle_script,
    "idea_from_ref": _handle_idea_from_ref, "idea_from_node": _handle_idea_from_node, "carousel_script": _handle_carousel_script,
    "hooks_more": _handle_hooks_more, "idea_breakdown": _handle_idea_breakdown,
    "viral_scan": _handle_viral_scan,
}


def run_job(db: WMVDB, job: dict) -> dict:
    job_id = int(job["id"])
    reached, spent = cap_reached(db)
    if reached:
        store.finish_job(db, job_id, "failed", error=str(CapReached(spent)))
        return store.get_job(db, job_id) or job
    handler = HANDLERS.get(job["kind"])
    if handler is None:
        store.finish_job(db, job_id, "failed", error=f"unknown job kind {job['kind']!r}")
        return store.get_job(db, job_id) or job
    try:
        result, cost = handler(db, job, lambda stage: store.set_job_stage(db, job_id, stage))
        store.finish_job(db, job_id, "done", cost_usd=cost, result=result)
        log.info("wmv job %s %s done · est. cost $%.4f", job_id, job["kind"], cost)
    except Exception as e:  # noqa: BLE001 — every failure lands on the job row
        cost = float(getattr(e, "cost_usd", 0.0) or 0.0)
        code = getattr(e, "code", type(e).__name__)
        store.finish_job(db, job_id, "failed", cost_usd=cost, error=f"{code}: {e}")
        log.warning("wmv job %s %s failed · est. cost $%.4f · %s: %s", job_id, job["kind"], cost, code, e)
    return store.get_job(db, job_id) or job


def run_next(db: WMVDB) -> dict | None:
    store.ensure_schema(db)
    job = store.claim_next_job(db)
    return run_job(db, job) if job else None


def drain(db: WMVDB, max_jobs: int = 100) -> list[dict]:
    """Run queued jobs synchronously (tests, CLI)."""
    done = []
    while len(done) < max_jobs:
        job = run_next(db)
        if job is None:
            break
        done.append(job)
    return done


def sync_kronus_reels(db: WMVDB, source: Path | None = None) -> dict | None:
    """Import reels when the Kronus reels-kg DB changes (the Telegram bot scp's it here after each reel).

    Keyed on the source file's mtime, kept in wmv_meta, so an unchanged file is never re-imported.
    """
    path = Path(source or config.WMV_REELS_WATCH_DB).expanduser() if (source or config.WMV_REELS_WATCH_DB) else None
    if path is None or not path.exists():
        return None
    mtime = str(path.stat().st_mtime_ns)
    row = db.conn.execute("SELECT value FROM wmv_meta WHERE key='kronus_reels_mtime'").fetchone()
    if row and row[0] == mtime:
        return None
    from .ingest_reels import import_reels
    result = import_reels(db, path)
    db.conn.execute("INSERT OR REPLACE INTO wmv_meta(key, value) VALUES('kronus_reels_mtime', ?)", (mtime,))
    db.conn.commit()
    log.info("wmv: imported Kronus reels from %s: %s", path, result)
    return result


class Worker(threading.Thread):
    def __init__(self, db_path: Any = None, poll_seconds: float = 2.0):
        super().__init__(name="wmv-worker", daemon=True)
        self.db_path = db_path
        self.poll_seconds = poll_seconds
        self.stop_event = threading.Event()

    def run(self) -> None:
        db = WMVDB(self.db_path or config.WMV_DB_PATH)
        try:
            store.ensure_schema(db)
            requeued = store.requeue_stale_jobs(db)
            if requeued:
                log.info("wmv worker requeued %s stale running job(s)", requeued)
            last_reel_sync = float("-inf")
            while not self.stop_event.is_set():
                try:
                    job = run_next(db)
                except Exception:  # noqa: BLE001 — keep the worker alive
                    log.exception("wmv worker loop error")
                    job = None
                if job is None:
                    if time.monotonic() - last_reel_sync >= config.WMV_REELS_WATCH_SECONDS:
                        last_reel_sync = time.monotonic()
                        try:
                            sync_kronus_reels(db)
                        except Exception:  # noqa: BLE001 — a bad source file must not stop the worker
                            log.exception("wmv Kronus reels sync failed")
                    self.stop_event.wait(self.poll_seconds)
        finally:
            db.close()

    def stop(self, timeout: float = 5.0) -> None:
        self.stop_event.set()
        self.join(timeout)


_worker: Worker | None = None
_worker_lock = threading.Lock()


def start_worker(force: bool = False) -> Worker | None:
    global _worker
    if not (config.WMV_WORKER or force):
        return None
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = Worker()
            _worker.start()
            log.info("wmv worker started (db %s, cap $%.2f/day)", config.WMV_DB_PATH, config.WMV_DAILY_USD_CAP)
        return _worker


def stop_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker is not None:
            _worker.stop()
            _worker = None
