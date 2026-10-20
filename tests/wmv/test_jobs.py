"""Background jobs: queue, daily cap, failure path, chaining, the worker thread."""
from __future__ import annotations

import time

import pytest

from reels_kg.wmv import config, jobs, store

from .content_helpers import cdb, mock_providers  # noqa: F401


def test_enqueue_and_claim_in_order(cdb):
    a = jobs.enqueue(cdb, "profile", {"handle": "a"})
    b = jobs.enqueue(cdb, "profile", {"handle": "b"})
    first = store.claim_next_job(cdb)
    assert first["id"] == a and first["status"] == "running" and store.claim_next_job(cdb)["id"] == b
    assert store.claim_next_job(cdb) is None


def test_unknown_kind_rejected(cdb):
    with pytest.raises(ValueError):
        store.create_job(cdb, "render", {})


def test_enqueue_refused_when_cap_reached(cdb, monkeypatch):
    cdb.record_job("blueprint", {}, "done", cost_usd=3.5)
    with pytest.raises(jobs.CapReached, match="WMV_DAILY_USD_CAP"):
        jobs.enqueue(cdb, "profile", {"handle": "x"})
    with pytest.raises(jobs.CapReached):
        jobs.enqueue_script(cdb, {"brief": "x"})


def test_queued_job_fails_instead_of_running_when_cap_reached(cdb):
    job_id = jobs.enqueue(cdb, "profile", {"handle": "x"})
    cdb.record_job("script", {}, "done", cost_usd=5.0)
    job = jobs.run_next(cdb)
    assert job["id"] == job_id and job["status"] == "failed" and "cap" in job["error"]


def test_failure_path_records_error_and_cost(cdb, monkeypatch):
    class Boom(RuntimeError):
        code = "ai_failed"
        cost_usd = 0.0123

    def handler(db, job, progress):
        progress("analyze")
        raise Boom("model said no")

    monkeypatch.setitem(jobs.HANDLERS, "blueprint", handler)
    jobs.enqueue(cdb, "blueprint", {"ref_id": 1})
    job = jobs.run_next(cdb)
    assert job["status"] == "failed" and job["error"] == "ai_failed: model said no"
    assert job["cost_usd"] == pytest.approx(0.0123) and job["finished_at"]
    assert cdb.spent_today_usd() == pytest.approx(0.0123)


def test_success_records_cost_and_result(cdb, monkeypatch):
    monkeypatch.setitem(jobs.HANDLERS, "profile", lambda db, job, progress: ({"ok": True}, 0.5))
    jobs.enqueue(cdb, "profile", {})
    job = jobs.run_next(cdb)
    assert job["status"] == "done" and job["result"] == {"ok": True} and job["cost_usd"] == 0.5


def test_unknown_handler_fails(cdb, monkeypatch):
    jobs.enqueue(cdb, "profile", {})
    monkeypatch.delitem(jobs.HANDLERS, "profile")
    assert jobs.run_next(cdb)["error"].startswith("unknown job kind")


def test_cap_reached_mid_queue_stops_spending(cdb, monkeypatch):
    monkeypatch.setitem(jobs.HANDLERS, "profile", lambda db, job, progress: ({}, 2.0))
    for _ in range(3):
        jobs.enqueue(cdb, "profile", {})
    statuses = [j["status"] for j in jobs.drain(cdb)]
    assert statuses == ["done", "done", "failed"]


def test_reel_ingest_chains_into_a_script(cdb, mock_providers):
    q = jobs.enqueue_reel(cdb, "https://www.instagram.com/reel/CHAIN1/")
    done = jobs.drain(cdb)
    assert [j["kind"] for j in done] == ["blueprint", "script"] and all(j["status"] == "done" for j in done)
    assert done[0]["result"]["next_job_id"] == done[1]["id"]
    script = store.get_script(cdb, done[0]["result"]["script_id"])
    assert script["reference_id"] == q["ref_id"] and script["status"] == "in_review"


def test_cached_blueprint_skips_second_gemini_pass(cdb, mock_providers):
    jobs.enqueue_reel(cdb, "https://www.instagram.com/reel/CACHE1/", auto_script=False)
    jobs.drain(cdb)
    again = jobs.enqueue_reel(cdb, "https://www.instagram.com/reel/CACHE1/?utm=x")
    assert again["cached"] and again["job_id"] is None and again["script_job_id"]


def test_auto_script_skipped_when_cap_hit_during_blueprint(cdb, mock_providers, monkeypatch):
    jobs.enqueue_reel(cdb, "https://www.instagram.com/reel/CAP1/")

    def capped(db, payload):
        raise jobs.CapReached(9.0)

    monkeypatch.setattr(jobs, "enqueue_script", capped)
    job = jobs.run_next(cdb)
    assert job["status"] == "done" and "cap" in job["result"]["next_error"] and "next_job_id" not in job["result"]


def test_blueprint_failure_marks_job_and_ref(cdb, mock_providers, monkeypatch):
    q = jobs.enqueue_reel(cdb, "https://www.instagram.com/reel/FAIL1/")
    from reels_kg.wmv import mock_providers as mp

    monkeypatch.setattr(mp.MockGemini, "multimodal_json", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    job = jobs.run_next(cdb)
    assert job["status"] == "failed" and "down" in job["error"]
    assert store.get_ref(cdb, q["ref_id"])["status"] == "failed"


def test_profile_job_queues_blueprints(cdb, mock_providers):
    jobs.enqueue_profile(cdb, "https://www.instagram.com/mock_creator/", 3)
    first = jobs.run_next(cdb)
    assert first["status"] == "done" and len(first["result"]["kept"]) == 3
    assert all(k["job_id"] for k in first["result"]["kept"])
    rest = jobs.drain(cdb)
    assert [j["kind"] for j in rest] == ["blueprint"] * 3 and all(j["status"] == "done" for j in rest)


def test_enqueue_profile_rejects_post_url(cdb):
    from reels_kg.wmv.profile import ProviderError

    with pytest.raises(ProviderError):
        jobs.enqueue_profile(cdb, "https://www.instagram.com/reel/ABC/", 3)


def test_requeue_stale_running_jobs(cdb):
    jobs.enqueue(cdb, "profile", {})
    store.claim_next_job(cdb)
    assert store.requeue_stale_jobs(cdb) == 1 and store.claim_next_job(cdb) is not None


def test_worker_thread_processes_jobs_and_stops(cdb, monkeypatch):
    monkeypatch.setitem(jobs.HANDLERS, "profile", lambda db, job, progress: ({"by": "worker"}, 0.0))
    job_id = jobs.enqueue(cdb, "profile", {})
    worker = jobs.Worker(db_path=cdb.db_path, poll_seconds=0.05)
    worker.start()
    deadline = time.time() + 5
    while time.time() < deadline and store.get_job(cdb, job_id)["status"] != "done":
        time.sleep(0.05)
    worker.stop()
    assert store.get_job(cdb, job_id)["result"] == {"by": "worker"} and not worker.is_alive()


def test_start_worker_respects_flag(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "WMV_WORKER", False)
    assert jobs.start_worker() is None
    monkeypatch.setattr(config, "WMV_DB_PATH", tmp_path / "w.sqlite")
    worker = jobs.start_worker(force=True)
    try:
        assert worker is not None and worker.is_alive() and jobs.start_worker(force=True) is worker
    finally:
        jobs.stop_worker()
    assert not worker.is_alive()
