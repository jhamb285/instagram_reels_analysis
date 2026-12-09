"""wmv_builder for carousel match builds (path "match"): input checks, work folders, brief, permissions, the two steps
(storyboard sheet, then render and register) and the dry run. The AI, the image generator and the site's carousel worker
are all faked; nothing leaves the temp folders."""
from __future__ import annotations

import copy
import json

import pytest

import fakes
import wmv_builder as wb

SID = "i10-then-and-now"


def run_cycle(env):
    return wb.cycle(env.api, env.builder, env.opts, free=lambda: 5 * 1024 ** 3)


def build(**over) -> dict:
    return fakes.make_carousel_build(**over)


def with_build(base: dict, **path_values) -> dict:
    """A deep copy of `base` with dotted keys replaced, e.g. with_build(b, **{"carousel.city": "paris"})."""
    out = copy.deepcopy(base)
    for dotted, value in path_values.items():
        *parents, last = dotted.split("__")
        node = out
        for key in parents:
            node = node[key]
        node[last] = value
    return out


def builder_for(env, b: dict | None = None) -> wb.Builder:
    env.builder.build = b or build()
    return env.builder


# ── check_build / check_carousel ──

def test_should_accept_a_well_formed_match_build():
    wb.check_build(build())


@pytest.mark.parametrize("over,message", [
    ({"script__studio_id": "I10-Bad Id"}, "unexpected carousel id"),
    ({"script__studio_id": "../x"}, "unexpected carousel id"),
    ({"carousel__city": "paris"}, "unexpected carousel city or design"),
    ({"carousel__design": "Panel Grid!"}, "unexpected carousel city or design"),
    ({"carousel__design": ""}, "unexpected carousel city or design"),
    ({"script__spec": None}, "no carousel spec"),
    ({"script__spec": {"slides": "x"}}, "no carousel spec"),
    ({"reference__shortcode": "a b"}, "no usable reference post"),
    ({"reference__shortcode": "ab"}, "no usable reference post"),
    ({"images__provider": "midjourney"}, "unexpected image settings"),
    ({"images__cap": "many"}, "unexpected image settings")])
def test_should_refuse_a_bad_carousel_value(over, message):
    with pytest.raises(wb.BuilderError, match=message):
        wb.check_build(with_build(build(), **over))


def test_should_refuse_a_build_with_no_reference():
    with pytest.raises(wb.BuilderError, match="no usable reference post"):
        wb.check_build(build(reference=None))


def test_should_refuse_the_match_path_on_a_non_carousel_build():
    with pytest.raises(wb.BuilderError, match="the match path is for carousels only"):
        wb.check_build(fakes.make_build(path="match"))


def test_should_answer_a_carousel_on_another_path_with_the_carousel_worker_message():
    with pytest.raises(wb.BuilderError, match=wb.CAROUSEL_MSG):
        wb.check_build(build(path="ai"))


def test_should_fail_a_bad_carousel_before_running_any_command(env):
    env.server.queue.append(with_build(build(), carousel__city="paris"))

    run_cycle(env)

    assert env.server.calls("/finish")[0]["status"] == "failed"
    assert not [a for a in env.runner.argvs() if a[0] != "pgrep"]


# ── paths, brief, argv, env ──

def test_should_keep_pictures_and_spec_in_the_kit_and_the_rest_in_the_build_state(env):
    paths = builder_for(env).carousel_paths()

    state = env.opts.state_root / "41"
    assert paths == {"project": env.root / "carousels/match" / SID, "spec": env.root / f"carousels/specs/{SID}.dubai.json",
                     "reference": state / "reference", "sheet": state / "sheet", "out": state / "out",
                     "slides": state / "out" / SID / "dubai" / "panel-grid"}


def test_should_fill_every_placeholder_of_the_brief(env):
    text = builder_for(env).carousel_brief()

    assert "{{" not in text and "}}" not in text


def test_should_put_the_builds_own_values_into_the_brief(env):
    b = with_build(build(), carousel__round=2, carousel__rejections=["too dark", "wrong skyline"])
    b["images"] = {"provider": "google", "cap": 12}

    text = builder_for(env, b).carousel_brief()

    assert all(v in text for v in (SID, "DgI449MF0Wq", "painted poster art", "- too dark\n- wrong skyline", "google"))
    assert str(env.root / "carousels/match" / SID) in text


def test_should_tell_the_model_to_look_harder_when_there_is_no_look_sheet(env):
    b = with_build(build(), reference__look=None)

    assert "(none was written: look harder yourself)" in builder_for(env, b).carousel_brief()


def test_should_say_none_when_there_are_no_rejections(env):
    assert "(none)" in builder_for(env).carousel_brief()


def test_should_let_the_ai_edit_only_the_picture_folder_the_spec_and_its_own_state(env):
    argv = builder_for(env).carousel_argv()

    allowed = argv[argv.index("--allowedTools") + 1:]
    project, state = env.root / "carousels/match" / SID, env.opts.state_root / "41"
    edits = {a for a in allowed if a.startswith(("Edit(", "Write("))}
    assert edits == {f"Edit(/{project}/**)", f"Write(/{project}/**)", f"Edit(/{env.root}/carousels/specs/{SID}.dubai.json)",
                     f"Write(/{env.root}/carousels/specs/{SID}.dubai.json)", f"Edit(/{state}/**)", f"Write(/{state}/**)"}


def test_should_allow_the_image_and_render_tools_but_no_shell_or_node(env):
    allowed = builder_for(env).carousel_argv()

    assert {"Bash(python3 scripts/gen-image.py:*)", "Bash(python3 carousels/render.py:*)", "Bash(node carousels/lint.mjs:*)"} <= set(allowed)
    assert not any(a in allowed for a in ("Bash", "Bash(node:*)", "Bash(npm run:*)", "Bash(rm:*)", "Bash(curl:*)"))


def test_should_run_headless_with_the_project_and_state_folders_only(env):
    argv = builder_for(env).carousel_argv()

    adds = [argv[i + 1] for i, a in enumerate(argv) if a == "--add-dir"]
    assert adds == [str(env.root / "carousels/match" / SID), str(env.opts.state_root / "41")]
    assert argv[:2] == ["claude", "-p"] and "--no-session-persistence" in argv and argv[argv.index("--permission-mode") + 1] == "acceptEdits"


def test_should_pass_the_image_provider_and_cap_to_the_generator(env):
    b = build()
    b["images"] = {"provider": "google", "cap": 12}

    assert builder_for(env, b).image_env() == {"WMV_IMAGE_PROVIDER": "google", "WMV_IMAGE_CAP": "12"}


def test_should_default_the_image_settings_to_higgsfield_and_twenty_four(env):
    assert builder_for(env, build(images=None)).image_env() == {"WMV_IMAGE_PROVIDER": "higgsfield", "WMV_IMAGE_CAP": "24"}


@pytest.mark.parametrize("stdout,returncode,expected", [("credits balance: 88.5", 0, 88.5), ("Balance: 12", 0, 12.0),
                                                        ("no number here", 0, None), ("balance: 5", 1, None)])
def test_should_read_the_credit_balance_from_the_generators_status(env, stdout, returncode, expected):
    b = builder_for(env)
    b.run = lambda argv, **kw: wb.Result(returncode, stdout)

    assert b.credits_left() == expected


# ── storyboard step ──

def writer(env, files: list[str], result: dict, slides: bool = False):
    def write(argv, input_text):
        state = env.opts.state_root / "41"
        for name in files:
            (state / "sheet" / name).parent.mkdir(parents=True, exist_ok=True)
            (state / "sheet" / name).write_bytes(b"JPG" + name.encode())
        if slides:
            folder = state / "out" / SID / "dubai" / "panel-grid"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "01.jpg").write_bytes(b"SLIDE")
        return json.dumps({"result": "done\nBUILDER_RESULT " + json.dumps(result)})
    return write


STORYBOARD_RESULT = {"ok": True, "option": "A", "title": "First two slides", "note": "cover and one inside", "files": ["option-A-1.jpg"]}


def test_should_upload_the_sheet_and_wait_for_approval_in_the_storyboard_step(env):
    env.runner.claude_writer = writer(env, ["option-A-1.jpg"], STORYBOARD_RESULT)
    env.server.queue.append(build())

    run_cycle(env)

    assert env.server.files[(41, "option-A-1.jpg")] == b"JPGoption-A-1.jpg"
    assert env.server.calls("/storyboard") == [{"option": "A", "title": "First two slides", "note": "cover and one inside",
                                                 "files": ["option-A-1.jpg"]}]
    assert env.server.calls("/finish") == [{"status": "waiting_approval", "error": ""}]


def test_should_write_the_sites_spec_into_the_kit_before_the_ai_starts(env):
    env.runner.claude_writer = writer(env, ["option-A-1.jpg"], STORYBOARD_RESULT)
    b = build()
    env.server.queue.append(b)

    run_cycle(env)

    spec_file = env.root / f"carousels/specs/{SID}.dubai.json"
    assert json.loads(spec_file.read_text()) == b["script"]["spec"] and (env.root / "carousels/match" / SID / "img").is_dir()


def test_should_copy_the_reference_slides_and_run_the_ai_with_image_settings_and_the_brief(env):
    env.runner.claude_writer = writer(env, ["option-A-1.jpg"], STORYBOARD_RESULT)
    env.server.queue.append(build())

    run_cycle(env)

    look_call = next(c for c in env.runner.calls if c["argv"][0] == "scripts/ref-look.sh")
    claude = next(c for c in env.runner.calls if c["argv"][0] == "claude")
    assert look_call["argv"][1:] == ["DgI449MF0Wq", str(env.opts.state_root / "41/reference")]
    assert claude["env"] == {"WMV_IMAGE_PROVIDER": "higgsfield", "WMV_IMAGE_CAP": "24"} and claude["timeout"] == 45 * 60
    assert "Step: **storyboard**" in claude["input"] and "{{" not in claude["input"]
    assert env.runner.calls.index(look_call) < env.runner.calls.index(claude)


def test_should_fail_the_build_when_a_reported_sheet_was_not_written(env):
    env.runner.claude_writer = writer(env, [], STORYBOARD_RESULT)
    env.server.queue.append(build())

    run_cycle(env)

    finish = env.server.calls("/finish")
    assert len(finish) == 1 and finish[0]["status"] == "failed" and "option-A-1.jpg was not written" in finish[0]["error"]


def test_should_fail_the_build_when_the_ai_reports_failure(env):
    env.runner.claude_writer = lambda a, i: json.dumps({"result": 'BUILDER_RESULT {"ok": false, "error": "no credits left"}'})
    env.server.queue.append(build())

    run_cycle(env)

    assert env.server.calls("/finish") == [{"status": "failed", "error": "no credits left"}]


def test_should_not_roll_back_a_failed_carousel_build(env):
    env.runner.claude_writer = lambda a, i: json.dumps({"result": "nothing useful"})
    env.server.queue.append(build())

    run_cycle(env)

    assert not any("vo-scripts" in c for c in env.runner.joined()) and not (env.opts.state_root / "41" / "backup").exists()


# ── render step ──

class FakeStudio:
    def __init__(self) -> None:
        self.specs: list[tuple] = []

    def put_spec(self, sid, city, spec) -> None:
        self.specs.append((sid, city, spec))


class FakeWorkerModule:
    class WorkerError(RuntimeError):
        pass

    def __init__(self, fail: str | None = None) -> None:
        self.uploads: list[tuple] = []
        self.fail = fail

    def upload_folder(self, studio, sid, city, design, city_dir, spec=None) -> dict:
        if self.fail:
            raise self.WorkerError(self.fail)
        self.uploads.append((sid, city, design, city_dir, spec, sorted(p.name for p in (city_dir / design).iterdir())))
        return {}


@pytest.fixture
def rendering(env, monkeypatch):
    studio, module = FakeStudio(), FakeWorkerModule()
    monkeypatch.setattr(env.api, "studio", lambda: studio)
    monkeypatch.setattr(wb, "carousel_worker", lambda: module)
    env.runner.claude_writer = writer(env, [], {"ok": True}, slides=True)
    env.server.queue.append(build(step="render", storyboard={"option": "A", "title": "t", "note": "n"}))
    return type("Rendering", (), {"studio": studio, "module": module})()


def with_balance(env, text: str = "balance: 88.5") -> None:
    inner = env.runner

    def run(argv, **kw):
        if argv[:3] == ["python3", "scripts/gen-image.py", "--project"] and "--status" in argv:
            return wb.Result(0, text)
        return inner(argv, **kw)

    env.builder.run = run


def test_should_put_the_spec_and_upload_the_rendered_slides_in_the_render_step(env, rendering):
    run_cycle(env)

    sid, city, spec = rendering.studio.specs[0]
    upload = rendering.module.uploads[0]
    assert (sid, city, spec["id"]) == (SID, "dubai", SID)
    assert upload[:3] == (SID, "dubai", "panel-grid") and upload[3] == env.opts.state_root / "41/out" / SID / "dubai" and upload[5] == ["01.jpg"]


def test_should_register_the_carousel_with_the_credits_left_and_finish_done(env, rendering):
    with_balance(env)

    run_cycle(env)

    assert env.server.calls("/carousel") == [{"studio_id": SID, "city": "dubai", "design": "panel-grid", "credits_left": 88.5}]
    assert env.server.calls("/finish") == [{"status": "done", "error": ""}]


def test_should_register_without_credits_when_the_balance_is_unknown(env, rendering):
    run_cycle(env)

    assert env.server.calls("/carousel") == [{"studio_id": SID, "city": "dubai", "design": "panel-grid"}]


def test_should_register_before_it_finishes(env, rendering):
    run_cycle(env)

    paths = env.server.paths()
    assert paths.index("POST 41/carousel") < paths.index("POST 41/finish")


def test_should_clear_the_rendered_slides_after_a_successful_build(env, rendering):
    run_cycle(env)

    assert not (env.opts.state_root / "41" / "out").exists()


def test_should_hand_the_approved_storyboard_to_the_ai_in_the_render_step(env, rendering):
    run_cycle(env)

    claude = next(c for c in env.runner.calls if c["argv"][0] == "claude")
    assert "Step: **render**" in claude["input"] and '"title": "t"' in claude["input"]


def test_should_keep_the_spec_the_ai_edited_during_the_approval_wait(env, rendering):
    kit_spec = env.root / f"carousels/specs/{SID}.dubai.json"
    kit_spec.parent.mkdir(parents=True)
    kit_spec.write_text(json.dumps({"id": SID, "slides": [{"layout": "cover"}], "edited": True}))
    state = env.opts.state_root / "41"
    state.mkdir(parents=True)
    (state / "spec-written").write_text("2")

    run_cycle(env)

    assert rendering.studio.specs[0][2].get("edited") is True


def test_should_fail_when_the_ai_rendered_no_slides(env, monkeypatch):
    monkeypatch.setattr(env.api, "studio", lambda: FakeStudio())
    env.runner.claude_writer = writer(env, [], {"ok": True})
    env.server.queue.append(build(step="render"))

    run_cycle(env)

    finish = env.server.calls("/finish")
    assert (finish[0]["status"], "rendered no slides" in finish[0]["error"]) == ("failed", True)
    assert env.server.calls("/carousel") == []


def test_should_report_an_upload_failure_and_not_register(env, rendering):
    rendering.module.fail = "No rendered folder"

    run_cycle(env)

    finish = env.server.calls("/finish")
    assert (finish[0]["status"], finish[0]["error"]) == ("failed", "No rendered folder") and env.server.calls("/carousel") == []


# ── dry run ──

def test_should_plan_the_storyboard_step_of_a_match_build(env):
    lines = wb.plan_lines(build(), env.opts)

    assert lines[0] == "build #41 carousel step=storyboard path=match city=dubai"
    assert any(l.startswith("write the spec to") and f"{SID}.dubai.json" in l for l in lines)
    assert any(l.startswith("scripts/ref-look.sh DgI449MF0Wq") for l in lines)
    assert lines[-1].startswith("upload sheet(s) from") and "finish waiting_approval" in lines[-1]


def test_should_plan_the_render_step_of_a_match_build(env):
    lines = wb.plan_lines(build(step="render"), env.opts)

    assert "put the spec, upload the slides, register the carousel, finish done" in lines[-1] and "panel-grid/01.jpg" in lines[-1]


def test_should_say_carousels_still_render_elsewhere_for_a_non_match_carousel(env):
    assert wb.plan_lines(build(path="ai"), env.opts) == [f"build #41 carousel: {wb.CAROUSEL_MSG}"]


def test_should_print_the_plan_in_a_dry_run_and_touch_nothing(env, tmp_path, capsys, monkeypatch):
    bf = tmp_path / "carousel-build.json"
    bf.write_text(json.dumps({"build": build()}))
    monkeypatch.setattr(wb, "single_instance", lambda *a: pytest.fail("dry run must not lock"))
    monkeypatch.setattr(wb, "load_settings", lambda: pytest.fail("dry run must not need the token"))
    monkeypatch.setattr(wb.subprocess, "Popen", lambda *a, **k: pytest.fail("dry run must not start a process"))

    code = wb.main(["--dry-run", "--build-file", str(bf), "--project", str(env.root)])

    out = capsys.readouterr().out
    assert code == 0 and "path=match" in out and "ref-look.sh DgI449MF0Wq" in out
    assert not (env.root / "carousels").exists() and not wb.LOG_FILE.exists()
