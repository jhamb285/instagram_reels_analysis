from __future__ import annotations

import copy
import hashlib
import json
import os
import time

import pytest

import fakes
import wmv_builder as wb


def entry_of(root, key="explainer"):
    return json.loads((root / "videos/_series/vo-scripts.json").read_text())["videos"][key]


def run_cycle(env):
    return wb.cycle(env.api, env.builder, env.opts, free=lambda: 5 * 1024 ** 3)


# ── changes applied to the entry ──

def test_say_change_sets_text_and_keeps_line_count():
    entry = fakes.vo_scripts()["videos"]["explainer"]
    build = fakes.make_build()
    wb.apply_changes(entry, build)
    assert entry["lines"][0]["text"] == "Where do tonight's plans live?"
    assert len(entry["lines"]) == 3


def test_say_change_uses_caption_for_text_and_say_for_voice():
    entry = fakes.vo_scripts()["videos"]["explainer"]
    build = fakes.make_build(changes=[{"target": "line 3", "field": "say", "before": "", "after": "We scan three hundred venues."}])
    build["script"]["draft"]["lines"][1]["caption"] = "We scan {{venues_scanned}} venues."
    wb.apply_changes(entry, build)
    assert (entry["lines"][2]["text"], entry["lines"][2]["say"]) == ("We scan {{venues_scanned}} venues.", "We scan three hundred venues.")


def test_voiced_off_sets_vo_false_and_keeps_text():
    entry = fakes.vo_scripts()["videos"]["explainer"]
    build = fakes.make_build(changes=[{"target": "line 1", "field": "voiced", "before": True, "after": False}])
    wb.apply_changes(entry, build)
    assert entry["lines"][0]["vo"] is False and entry["lines"][0]["text"].startswith("Where do")


def test_voiced_on_removes_vo_false():
    entry = fakes.vo_scripts()["videos"]["explainer"]
    build = fakes.make_build(changes=[{"target": "line 2", "field": "voiced", "before": False, "after": True}])
    wb.apply_changes(entry, build)
    assert "vo" not in entry["lines"][1]


def test_script_line_maps_a_displayed_line_to_its_entry_position():
    entry = fakes.vo_scripts()["videos"]["explainer"]
    build = fakes.make_build(changes=[{"target": "line 8", "field": "say", "before": "", "after": "Mapped."}])
    build["script"]["draft"]["lines"] = [{"n": 8, "script_line": 2, "say": "Mapped."}]
    wb.apply_changes(entry, build)
    assert entry["lines"][1]["text"] == "Mapped."


def test_hook_say_change_goes_to_the_hooks_first_line():
    entry = fakes.vo_scripts()["videos"]["explainer"]
    build = fakes.make_build(changes=[{"target": "hook A", "field": "say", "before": "", "after": "New hook words."}])
    wb.apply_changes(entry, build)
    assert entry["hooks"]["a"]["lines"][0]["text"] == "New hook words."


@pytest.mark.parametrize("change", [{"target": "line 1", "field": "on_screen", "before": "a", "after": "b"},
                                    {"target": "line 9", "field": "say", "before": "a", "after": "b"}])
def test_changes_the_voice_path_cannot_do_are_refused(change):
    with pytest.raises(wb.BuilderError):
        wb.apply_changes(fakes.vo_scripts()["videos"]["explainer"], fakes.make_build(changes=[change]))


# ── claim -> voice storyboard -> waiting_approval ──

def test_voice_storyboard_step_ends_waiting_approval(env):
    env.server.queue.append(fakes.make_build())
    assert run_cycle(env) == "handled"
    paths = env.server.paths()
    assert paths[:3] == ["GET limits", "POST claim", "POST 41/heartbeat"]
    assert env.server.calls("/storyboard")[0] == {"option": "A", "title": "Before and after, 1 changed beat(s)", "note": "line 1 say", "files": ["storyboard-1.jpg"]}
    assert env.server.calls("/finish") == [{"status": "waiting_approval", "error": ""}]
    assert (41, "storyboard-1.jpg") in env.server.files
    assert not env.lock.path.exists()


def test_voice_storyboard_runs_commands_in_order_and_keeps_the_working_changes(env):
    env.server.queue.append(fakes.make_build())
    run_cycle(env)
    kinds = [a[1] if a[0] == "node" else a[0] for a in env.runner.argvs()]
    assert kinds == ["scripts/build-vo.mjs", "scripts/hf-serial.sh", "ffmpeg", "ffmpeg"]
    assert env.runner.argvs()[0] == ["node", "scripts/build-vo.mjs", "explainer", "--city", "dubai"]
    assert entry_of(env.root)["lines"][0]["text"] == "Where do tonight's plans live?"
    state = json.loads((env.opts.state_root / "41/state.json").read_text())
    assert state["status"] == "prepared" and state["entry_before"]["lines"][0]["text"].startswith("Where do tonight")


def test_before_frame_is_cut_from_the_old_finished_video_at_the_midpoint(env):
    env.server.queue.append(fakes.make_build())
    run_cycle(env)
    before = next(a for a in env.runner.argvs() if a[0] == "ffmpeg" and "-ss" in a)
    assert before[before.index("-ss") + 1] == "1.55" and before[before.index("-i") + 1].endswith("videos/renders/WMV_Explainer_dubai.mp4")
    snap = next(a for a in env.runner.argvs() if a[0] == "scripts/hf-serial.sh")
    assert snap[2:] == ["snapshot", "--at", "1.55"]


# ── render step ──

def prepare_then_render(env, build_overrides=None, hook=False):
    first = fakes.make_build(**(build_overrides or {}))
    env.server.queue.append(first)
    run_cycle(env)
    env.first_phase = env.runner.joined()
    env.runner.calls.clear()
    env.server.requests.clear()
    second = copy.deepcopy(first)
    second["step"] = "render"
    second["storyboard"] = {"option": "A", "title": "t", "note": "n"}
    env.server.queue.append(second)
    assert run_cycle(env) == "handled"


def test_render_step_for_a_base_video_renders_masters_probes_and_uploads(env):
    prepare_then_render(env)
    cmds = env.runner.argvs()
    assert [c[0] for c in cmds] == ["ffprobe", "caffeinate", "npm", "ffprobe"]
    render = cmds[1]
    assert render[:5] == ["caffeinate", "-i", "npx", "--yes", wb.HF_PIN] and "--workers" in render and render[render.index("--workers") + 1] == "2"
    assert env.runner.calls[1]["env"] == {"HF_CAPTURE_PARALLEL_STREAM": "true"}
    assert cmds[2][:4] == ["npm", "run", "master", "--"]
    assert (41, "WMV_Explainer_dubai_r41.mp4") in env.server.files
    assert env.server.calls("/video") == [{"file": "WMV_Explainer_dubai_r41.mp4", "city": "dubai", "duration_s": 36.0}]
    assert env.server.calls("/finish") == [{"status": "done", "error": ""}]
    assert not list((env.opts.state_root / "41/out").glob("*"))
    assert not env.lock.path.exists()


def test_render_step_after_a_lost_state_prepares_again(env):
    build = fakes.make_build(step="render", storyboard={"option": "A", "title": "t", "note": "n"})
    env.server.queue.append(build)
    run_cycle(env)
    assert ["node", "scripts/build-vo.mjs", "explainer", "--city", "dubai"] in env.runner.argvs()
    assert env.server.calls("/finish") == [{"status": "done", "error": ""}]


def test_motion_hook_cut_uses_the_hook_cut_script_and_keeps_the_old_file(env):
    changes = [{"target": "hook A", "field": "say", "before": "", "after": "Guess how many venues now."}]
    piece = {"code": "17.2", "key": "WMV_Explainer_dubai_hookA", "city": "dubai", "cut": "hook", "hook_id": "A"}
    prepare_then_render(env, {"changes": changes, "piece": piece})
    assert "node scripts/build-vo.mjs explainer:a --city dubai" in env.first_phase
    cuts = [a for a in env.runner.argvs() if "scripts/build-hook-cuts.sh" in a]
    assert [c[-3:] for c in cuts] == [["explainer", "a", "base"], ["explainer", "a", "hook"], ["explainer", "a", "cut"]]
    assert all(c["env"].get("CITY") == "dubai" for c in env.runner.calls if "scripts/build-hook-cuts.sh" in c["argv"])
    assert env.server.files[(41, "WMV_Explainer_dubai_hookA_r41.mp4")] == b"NEWHOOK"
    assert (env.root / "videos/renders/hooks/WMV_Explainer_dubai_hookA.mp4").read_bytes() == b"OLDHOOK"
    assert not any(a[:3] == ["npm", "run", "master"] for a in env.runner.argvs())


def test_motion_hook_cut_skips_the_base_render_when_a_base_raw_exists_and_only_the_hook_changed(env):
    raw = env.root / "videos/renders/raw/WMV_Explainer_dubai.raw.mp4"
    raw.parent.mkdir(parents=True)
    raw.write_bytes(b"x")
    changes = [{"target": "hook A", "field": "say", "before": "", "after": "Again."}]
    piece = {"code": "17.2", "key": "WMV_Explainer_dubai_hookA", "city": "dubai", "cut": "hook", "hook_id": "A"}
    prepare_then_render(env, {"changes": changes, "piece": piece})
    cuts = [a[-1] for a in env.runner.argvs() if "scripts/build-hook-cuts.sh" in a]
    assert cuts == ["hook", "cut"]


def test_vox2_b_hook_runs_family_followups_and_the_vox2_cut_script(env):
    root = env.root
    stale = root / "videos/renders/vox2/parts/guess_hookb.mp4"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"old part")
    changes = [{"target": "hook B", "field": "say", "before": "", "after": "How many do you really follow?"}]
    build = fakes.make_build(changes=changes, piece={"code": "17.2", "key": "WMV_Vox2_guess_dubai_hookB", "city": "dubai", "cut": "hook", "hook_id": "B"},
                             script={"id": 1, "version": 1, "kind": "reel", "build_key": "vox2-guess", "project_dir": "videos/WMV_Vox2/guess", "draft": {"lines": []}})
    env.server.queue.append(build)
    run_cycle(env)
    argvs = env.runner.argvs()
    assert ["node", "scripts/build-vo.mjs", "vox2-guess:b", "--city", "dubai", "--engine", "kokoro"] in argvs
    assert ["node", "videos/WMV_Vox2/sync-words.mjs", "guess"] in argvs
    assert ["node", "videos/WMV_Vox2/_kit/add-sfx.mjs", "guess"] in argvs
    assert argvs.index(["node", "videos/WMV_Vox2/sync-words.mjs", "guess"]) < argvs.index(["node", "videos/WMV_Vox2/_kit/add-sfx.mjs", "guess"])
    env.runner.calls.clear()
    second = copy.deepcopy(build)
    second["step"] = "render"
    second["storyboard"] = {"option": "A", "title": "t", "note": "n"}
    env.server.queue.append(second)
    run_cycle(env)
    assert ["caffeinate", "-i", "videos/WMV_Vox2/_kit/build-hook-cuts.sh"] in env.runner.argvs()
    assert env.server.files[(41, "WMV_Vox2_guess_dubai_hookB_r41.mp4")] == b"VOX2HOOKB"
    assert not stale.exists()  # the stale part is removed so the cut script re-renders it


# ── failures, rollback, lock ──

def test_failure_rolls_back_entry_files_and_audio_and_reports(env):
    env.runner.fail_on = "scripts/hf-serial.sh"
    env.server.queue.append(fakes.make_build())
    run_cycle(env)
    finish = env.server.calls("/finish")
    assert len(finish) == 1 and finish[0]["status"] == "failed" and "snapshot failed" in finish[0]["error"]
    assert entry_of(env.root) == fakes.vo_scripts()["videos"]["explainer"]
    proj = env.root / "videos/WMV_Explainer"
    assert (proj / "audio/vo/l01.mp3").read_bytes() == b"OLDVOICE"
    assert (proj / "index.html").read_text() == "<html>old vo block</html>"
    assert not env.lock.path.exists()


def test_failure_in_build_vo_removes_new_files_and_releases_the_lock(env):
    env.runner.fail_on = "build-vo.mjs"
    env.runner.mutate_on_vo = False
    env.server.queue.append(fakes.make_build())
    run_cycle(env)
    assert env.server.calls("/finish")[0]["status"] == "failed"
    assert entry_of(env.root) == fakes.vo_scripts()["videos"]["explainer"]
    assert not env.lock.path.exists()


def test_failed_hook_render_restores_the_overwritten_old_file(env):
    piece = {"code": "17.2", "key": "WMV_Explainer_dubai_hookA", "city": "dubai", "cut": "hook", "hook_id": "A"}
    changes = [{"target": "hook A", "field": "say", "before": "", "after": "x"}]
    first = fakes.make_build(changes=changes, piece=piece)
    env.server.queue.append(first)
    run_cycle(env)
    second = copy.deepcopy(first)
    second["step"] = "render"
    env.runner.probe = {"streams": [{"codec_type": "video", "width": 720, "height": 1280, "r_frame_rate": "30/1"}], "format": {"duration": "36"}}
    env.server.queue.append(second)
    run_cycle(env)
    assert env.server.calls("/finish")[-1]["status"] == "failed"
    assert (env.root / "videos/renders/hooks/WMV_Explainer_dubai_hookA.mp4").read_bytes() == b"OLDHOOK"
    assert not env.lock.path.exists()


def test_rollback_step_restores_a_rejected_storyboard(env):
    first = fakes.make_build()
    env.server.queue.append(first)
    run_cycle(env)
    assert entry_of(env.root) != fakes.vo_scripts()["videos"]["explainer"]
    env.server.queue.append(fakes.make_build(step="rollback"))
    run_cycle(env)
    assert entry_of(env.root) == fakes.vo_scripts()["videos"]["explainer"]
    assert env.server.calls("/finish")[-1] == {"status": "done", "error": ""}


def test_cancel_during_a_heartbeat_fails_the_build_and_rolls_back(env):
    env.server.queue.append(fakes.make_build())
    env.server.cancel = True
    run_cycle(env)
    assert env.server.calls("/finish")[-1]["error"] == "cancelled"
    assert entry_of(env.root) == fakes.vo_scripts()["videos"]["explainer"]


def test_a_409_on_heartbeat_drops_the_build_without_finishing(env):
    env.server.queue.append(fakes.make_build())
    env.server.heartbeat_status = 409
    run_cycle(env)
    assert env.server.calls("/finish") == []
    assert not env.lock.path.exists()


def test_carousel_builds_are_answered_failed(env):
    env.server.queue.append(fakes.make_build(kind="carousel", path="ai"))
    run_cycle(env)
    assert env.server.calls("/finish") == [{"status": "failed", "error": "carousels still render through the carousel worker"}]
    assert env.runner.calls == [c for c in env.runner.calls if c["argv"][0] == "pgrep"]


def test_unexpected_build_values_are_refused_before_any_command(env):
    env.server.queue.append(fakes.make_build(script={"build_key": "../x", "project_dir": "videos/a", "draft": {}}))
    run_cycle(env)
    assert env.server.calls("/finish")[0]["status"] == "failed"
    assert not [a for a in env.runner.argvs() if a[0] != "pgrep"]


def test_lock_released_when_the_process_is_killed_mid_command(env):
    class Boom(BaseException):
        pass

    def killed(argv, **kw):
        if argv[:2] == ["node", "scripts/build-vo.mjs"]:
            assert env.lock.path.exists()
            raise Boom()
        return env.runner(argv, **kw)

    env.builder.run = killed
    env.server.queue.append(fakes.make_build())
    with pytest.raises(Boom):
        run_cycle(env)
    assert not env.lock.path.exists()
    assert env.server.calls("/finish")[0]["status"] == "failed"


# ── guards ──

def test_low_disk_skips_without_claiming(env):
    env.server.queue.append(fakes.make_build())
    assert wb.cycle(env.api, env.builder, env.opts, free=lambda: 500 * 1024 ** 2) == "low-disk"
    assert env.server.requests == []
    assert "need 1 GB" in wb.LOG_FILE.read_text()


def test_daily_cap_skips_without_claiming(env):
    env.server.limits = {"builds_today": 6, "cap": 6}
    env.server.queue.append(fakes.make_build())
    assert run_cycle(env) == "cap"
    assert env.server.paths() == ["GET limits"]


def test_busy_lock_skips_without_claiming(env):
    env.lock.path.mkdir()
    assert run_cycle(env) == "busy"
    assert env.server.requests == []


def test_idle_when_nothing_is_queued(env):
    assert run_cycle(env) == "idle"


def test_stale_lock_is_taken_over_only_when_no_heavy_job_runs(env):
    old = time.time() - 31 * 60
    env.lock.path.mkdir()
    os.utime(env.lock.path, (old, old))
    env.runner.running_heavy = True
    assert env.lock.busy() and not env.lock.try_acquire()
    env.runner.running_heavy = False
    assert not env.lock.busy() and env.lock.try_acquire()
    env.lock.release()
    assert not env.lock.path.exists()


def test_a_fresh_lock_is_never_stale(env):
    env.lock.path.mkdir()
    assert env.lock.busy()


def test_single_instance_refuses_a_second_copy(tmp_path):
    first = wb.single_instance(tmp_path / "x.lock")
    assert first is not None and wb.single_instance(tmp_path / "x.lock") is None


# ── uploads ──

def test_chunked_upload_sends_512k_chunks_in_order_and_the_server_reassembles_it(env, tmp_path):
    data = os.urandom(1_300_000)
    f = tmp_path / "clip.mp4"
    f.write_bytes(data)
    env.server.chunk_size = 1024 * 1024  # the worker still caps a request at 512 KiB
    env.api.upload(7, f)
    chunks = next(iter(env.server.uploads.values()))["chunks"]
    assert sorted(chunks) == [0, 1, 2]
    assert [len(chunks[i]) for i in (0, 1, 2)] == [524288, 524288, 1_300_000 - 2 * 524288]
    assert env.server.files[(7, "clip.mp4")] == data
    assert next(iter(env.server.uploads.values()))["sha"] == hashlib.sha256(data).hexdigest()


def test_chunk_is_retried_after_a_413(env, tmp_path):
    f = tmp_path / "a.jpg"
    f.write_bytes(os.urandom(700_000))
    env.server.fail_chunk_once = {1: 413}
    env.api.upload(7, f)
    assert (7, "a.jpg") in env.server.files


def test_chunk_that_keeps_failing_fails_the_upload(env, tmp_path):
    f = tmp_path / "a.jpg"
    f.write_bytes(b"x" * 10)
    env.server.fail_chunk_once = {0: 500}
    with pytest.raises(wb.BuilderError, match="chunk 0"):
        env.api.upload(7, f)


def test_empty_file_still_uploads_one_chunk(env, tmp_path):
    f = tmp_path / "e.jpg"
    f.write_bytes(b"")
    env.api.upload(7, f)
    assert env.server.files[(7, "e.jpg")] == b""


# ── ai path ──

def ai_writer(env, files, result):
    def write(argv, input_text):
        sheet = env.opts.state_root / "41" / "sheet"
        for name in files:
            (sheet / name).parent.mkdir(parents=True, exist_ok=True)
            (sheet / name).write_bytes(b"JPG" + name.encode())
        return json.dumps({"result": "done\nBUILDER_RESULT " + json.dumps(result)})
    return write


def test_ai_storyboard_for_a_new_reel_uploads_three_options(env):
    opts = [{"option": o, "title": f"Look {o}", "note": "n", "files": [f"option-{o}-1.jpg"]} for o in "ABC"]
    env.runner.claude_writer = ai_writer(env, [f"option-{o}-1.jpg" for o in "ABC"], {"ok": True, "options": opts})
    env.server.queue.append(fakes.make_build(kind="reel_new", path="ai", piece=None, new_piece_code="18.1",
                                             script={"id": 1, "version": 1, "kind": "reel", "build_key": None, "project_dir": "videos/WMV_New", "draft": {"lines": []}}))
    (env.root / "videos/WMV_New").mkdir()
    run_cycle(env)
    claude = next(c for c in env.runner.calls if c["argv"][0] == "claude")
    assert claude["argv"][claude["argv"].index("--model") + 1] == "opus" and claude["timeout"] == 45 * 60
    assert "Build id: 41" in claude["input"] and "Step: **storyboard**" in claude["input"] and "{{" not in claude["input"]
    assert [c["option"] for c in env.server.calls("/storyboard")] == ["A", "B", "C"]
    assert env.server.calls("/finish") == [{"status": "waiting_approval", "error": ""}]
    assert (41, "option-B-1.jpg") in env.server.files


def test_ai_edit_permissions_are_limited_to_the_project_dir(env):
    env.runner.claude_writer = ai_writer(env, ["option-A-1.jpg"], {"ok": True, "option": "A", "title": "t", "note": "n", "files": ["option-A-1.jpg"]})
    env.server.queue.append(fakes.make_build(path="ai", changes=[{"target": "line 1", "field": "on_screen", "before": "a", "after": "b"}]))
    run_cycle(env)
    argv = next(c for c in env.runner.calls if c["argv"][0] == "claude")["argv"]
    allowed = argv[argv.index("--allowedTools") + 1:]
    assert f"Edit(/{env.root}/videos/WMV_Explainer/**)" in allowed
    assert not any(a.startswith("Edit(") and "WMV_Explainer" not in a and "wmv-builder" not in a and "state" not in a for a in allowed)


def test_ai_render_step_uploads_the_file_claude_wrote(env):
    def write(argv, input_text):
        out = env.opts.state_root / "41/out/WMV_Explainer_dubai_r41.mp4"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"AIVIDEO")
        return json.dumps({"result": "BUILDER_RESULT " + json.dumps({"ok": True, "duration_s": 36})})
    env.runner.claude_writer = write
    env.server.queue.append(fakes.make_build(path="ai", step="render", storyboard={"option": "A", "title": "t", "note": "n"}))
    run_cycle(env)
    assert env.server.files[(41, "WMV_Explainer_dubai_r41.mp4")] == b"AIVIDEO"
    assert env.server.calls("/finish") == [{"status": "done", "error": ""}]


def test_ai_failure_result_becomes_a_failed_build(env):
    env.runner.claude_writer = lambda a, i: json.dumps({"result": 'BUILDER_RESULT {"ok": false, "error": "check found 3 errors"}'})
    env.server.queue.append(fakes.make_build(path="ai"))
    run_cycle(env)
    assert env.server.calls("/finish") == [{"status": "failed", "error": "check found 3 errors"}]


def test_ai_run_without_a_result_line_fails(env):
    env.runner.claude_writer = lambda a, i: json.dumps({"result": "I did some things"})
    env.server.queue.append(fakes.make_build(path="ai"))
    run_cycle(env)
    assert "no BUILDER_RESULT" in env.server.calls("/finish")[0]["error"]


# ── "Match the reference reel" ──

REF = {"shortcode": "DefcvQ0NF4L", "url": "https://www.instagram.com/reel/DefcvQ0NF4L/", "thumb": "t.jpg", "duration_s": 11.19}


def reference_build(**over):
    values = {"kind": "reel_new", "path": "ai", "piece": None, "new_piece_code": "157.2", "reference": dict(REF),
              "script": {"id": 1, "version": 1, "kind": "reel", "build_key": None, "project_dir": None, "draft": {"lines": []}}}
    return fakes.make_build(**{**values, **over})


@pytest.fixture()
def ref_env(env, tmp_path):
    env.opts.reference_dir = tmp_path / "reels"
    env.opts.reference_dir.mkdir()
    (env.opts.reference_dir / "DefcvQ0NF4L.mp4").write_bytes(b"REEL")
    return env


def test_reference_storyboard_extracts_frames_before_claude_and_asks_for_one_side_by_side_option(ref_env):
    ref_env.runner.claude_writer = ai_writer(ref_env, ["option-A-1.jpg"], {"ok": True, "option": "A", "title": "Faithful recreation", "note": "n", "files": ["option-A-1.jpg"]})
    ref_env.server.queue.append(reference_build())
    run_cycle(ref_env)
    stages = [c["stage"] for c in ref_env.runner.calls if c["stage"]]
    assert stages.index("reference-sheet") < stages.index("claude")
    brief = next(c for c in ref_env.runner.calls if c["argv"][0] == "claude")["input"]
    assert "This build matches a reference reel" in brief and "41/reference/frames" in brief and "{{" not in brief
    assert "report ONE option `A`" in brief and "THREE storyboard options" not in brief
    assert [c["option"] for c in ref_env.server.calls("/storyboard")] == ["A"]


def test_reference_frames_come_from_the_downloaded_reel(ref_env):
    ref_env.runner.claude_writer = ai_writer(ref_env, ["option-A-1.jpg"], {"ok": True, "option": "A", "title": "t", "note": "n", "files": ["option-A-1.jpg"]})
    ref_env.server.queue.append(reference_build())
    run_cycle(ref_env)
    frames = next(c["argv"] for c in ref_env.runner.calls if c["stage"] == "reference-frames")
    assert frames[frames.index("-i") + 1] == str(ref_env.opts.reference_dir / "DefcvQ0NF4L.mp4")
    assert frames[-1].endswith("reference/frames/%03d.jpg")


def test_reference_build_fails_with_a_clear_message_when_the_reel_is_not_on_this_mac(env, tmp_path):
    env.opts.reference_dir = tmp_path / "empty"
    env.server.queue.append(reference_build())
    run_cycle(env)
    assert "not on this Mac" in env.server.calls("/finish")[0]["error"]
    assert not any(c["argv"][0] == "claude" for c in env.runner.calls)


def test_reference_build_refuses_a_shortcode_that_is_not_one(ref_env):
    ref_env.server.queue.append(reference_build(reference={**REF, "shortcode": "../../etc"}))
    run_cycle(ref_env)
    assert "no usable reference" in ref_env.server.calls("/finish")[0]["error"]


def test_a_normal_ai_build_has_no_reference_section(env):
    env.runner.claude_writer = ai_writer(env, ["option-A-1.jpg"], {"ok": True, "option": "A", "title": "t", "note": "n", "files": ["option-A-1.jpg"]})
    env.server.queue.append(fakes.make_build(path="ai"))
    run_cycle(env)
    brief = next(c for c in env.runner.calls if c["argv"][0] == "claude")["input"]
    assert "This build matches a reference reel" not in brief and "{{REFERENCE}}" not in brief


def test_dry_run_lists_the_reference_steps(ref_env):
    lines = wb.plan_lines(reference_build(), ref_env.opts)
    assert any(line.startswith("reference reel") and "MISSING" not in line for line in lines)
    assert any("[reference-sheet]" in line for line in lines)


# ── probe checks ──

@pytest.mark.parametrize("mutate,message", [
    (lambda i: i["streams"][0].update(width=720, height=1280), "not 1080x1920"),
    (lambda i: i["streams"][0].update(r_frame_rate="25/1"), "not 30"),
    (lambda i: i["streams"].pop(1), "no audio"),
    (lambda i: i["format"].update(duration="50"), "15%"),
])
def test_probe_rejects_bad_renders(mutate, message):
    info = copy.deepcopy(fakes.PROBE_OK)
    mutate(info)
    with pytest.raises(wb.BuilderError, match=message):
        wb.check_probe(info, 36.0)


def test_probe_accepts_a_good_render_within_15_percent():
    assert wb.check_probe(copy.deepcopy(fakes.PROBE_OK), 33.0) == 36.0


# ── dry run ──

def test_dry_run_prints_the_plan_and_touches_nothing(env, tmp_path, capsys, monkeypatch):
    before = (env.root / "videos/_series/vo-scripts.json").read_bytes()
    bf = tmp_path / "build.json"
    bf.write_text(json.dumps(fakes.make_build(step="render")))
    state_root = tmp_path / "dry-state"
    monkeypatch.setattr(wb, "STATE_ROOT", state_root)
    monkeypatch.setattr(wb, "single_instance", lambda *a: pytest.fail("dry run must not lock"))
    monkeypatch.setattr(wb, "load_settings", lambda: pytest.fail("dry run must not need the token"))
    monkeypatch.setattr(wb.subprocess, "Popen", lambda *a, **k: pytest.fail("dry run must not start a process"))
    assert wb.main(["--dry-run", "--build-file", str(bf), "--project", str(env.root)]) == 0
    out = capsys.readouterr().out
    assert "build-vo.mjs explainer --city dubai" in out and "--workers 2" in out and "npm run master" in out
    assert "change: line 1 say" in out
    assert (env.root / "videos/_series/vo-scripts.json").read_bytes() == before
    assert not state_root.exists() and not wb.LOG_FILE.exists()


def test_dry_run_of_an_ai_build_and_a_carousel(env, tmp_path, capsys):
    for build, expect in ((fakes.make_build(path="ai"), "--model opus"), (fakes.make_build(kind="carousel"), "carousels still render")):
        bf = tmp_path / "b.json"
        bf.write_text(json.dumps({"build": build}))
        assert wb.main(["--dry-run", "--build-file", str(bf), "--project", str(env.root)]) == 0
        assert expect in capsys.readouterr().out
    assert not wb.LOG_FILE.exists()


# ── the real runner (harmless commands only) ──

def test_real_runner_captures_output_and_exit_code(tmp_path):
    res = wb.Runner()(["/bin/sh", "-c", "echo hello; exit 3"], cwd=tmp_path)
    assert (res.returncode, res.stdout.strip()) == (3, "hello")


def test_real_runner_kills_a_command_that_runs_too_long(tmp_path, monkeypatch):
    monkeypatch.setattr(wb, "HEARTBEAT_SECONDS", 0.1)
    with pytest.raises(wb.BuilderError, match="timed out"):
        wb.Runner()(["/bin/sleep", "30"], cwd=tmp_path, timeout=0.3)
