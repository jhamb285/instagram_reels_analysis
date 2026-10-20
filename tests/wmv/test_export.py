"""Export to vo-scripts.json entries, checked against the real file's schema, plus pull-approved.mjs --dry."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from reels_kg.wmv import config, export, review, store, writer

from .content_helpers import VO_SCRIPTS, FakeGemini, cdb, clean_script  # noqa: F401

PULL_SCRIPT = Path(config.HYPERFRAMES_ROOT) / "scripts/pull-approved.mjs"


@pytest.fixture
def real_spec() -> dict:
    if not VO_SCRIPTS.exists():
        pytest.skip("vo-scripts.json not on this machine")
    return json.loads(VO_SCRIPTS.read_text())


def _approved_script(db, hook_pick="b") -> int:
    result = writer.run_script_job(db, {"brief": "plans you never see", "city": "dubai"},
                                   gemini=FakeGemini(text_responses=[clean_script()]))
    review.review_script(db, result["script_id"], "approve", hook_pick=hook_pick)
    return result["script_id"]


def test_timed_lines_are_cumulative_at_2_6_words_per_second():
    lines = export.timed_lines(["one two three four five six seven eight nine ten eleven twelve thirteen",
                                "In {{city_venues_scanned}} venues."])
    assert lines[0] == {"at": 0.3, "by": round(0.3 + 13 / 2.6, 2), "text": lines[0]["text"], "speed": 1.15, "pin": True}
    assert lines[1]["at"] == round(lines[0]["by"] + 0.5, 2) and lines[1]["by"] == round(lines[1]["at"] + 3 / 2.6, 2)


def test_say_only_when_voice_differs():
    assert export.say_for("Go to wheresmyvibe.com & pick.") == "Go to wheres my vibe dot com and pick."
    assert export.say_for("Tonight is allowed.") is None


def test_export_matches_real_vo_scripts_schema(cdb, real_spec):
    script_id = _approved_script(cdb)
    data = export.export_script(cdb, script_id)
    entry, videos = data["entry"], real_spec["videos"]
    real_top = set().union(*(v.keys() for v in videos.values())) | {"_hook_pick"}
    real_line = set().union(*(line.keys() for v in videos.values() for line in v["lines"]))
    real_hook = set().union(*(h.keys() for v in videos.values() for h in (v.get("hooks") or {}).values()))
    assert set(entry) <= real_top and {"dir", "voice", "lines", "hooks"} <= set(entry)
    assert all(set(line) <= real_line for line in entry["lines"])
    assert all(set(h) <= real_hook for h in entry["hooks"].values())
    hook_line_keys = set().union(*(line.keys() for v in videos.values() for h in (v.get("hooks") or {}).values()
                                   for line in h["lines"]))
    assert all(set(line) <= hook_line_keys for h in entry["hooks"].values() for line in h["lines"])
    assert export.validate_entry(entry) == [] and data["key"] not in videos
    assert entry["_hook_pick"] == "b" and entry["hooks"]["b"]["format"] == "behaviour_enemy"


def test_validator_accepts_every_real_entry(real_spec):
    for key, entry in real_spec["videos"].items():
        problems = [p for p in export.validate_entry(entry) if "timing" not in p]  # real files have overlapping pins
        assert problems == [], key


def test_vox2_guess_mirrors_our_line_shape(real_spec):
    guess = real_spec["videos"]["vox2-guess"]
    assert set(guess["lines"][0]) == {"at", "by", "text", "speed", "pin"}
    assert set(export.timed_lines(["Tonight is allowed."])[0]) == set(guess["lines"][0])


@pytest.mark.parametrize("bad,problem", [({"lines": [], "hooks": {}}, "dir"),
                                        ({"dir": "d", "voice": "v", "lines": [{"at": 2, "by": 1, "text": "x"}], "hooks": {}}, "timing"),
                                        ({"dir": "d", "voice": "v", "lines": [{"at": 1}], "hooks": {"a": {}}}, "needs")])
def test_validate_entry_problems(bad, problem):
    assert any(problem in p for p in export.validate_entry(bad))


def test_export_requires_approval(cdb):
    result = writer.run_script_job(cdb, {"brief": "x"}, gemini=FakeGemini(text_responses=[clean_script()]))
    with pytest.raises(export.ExportError, match="approve it"):
        export.export_script(cdb, result["script_id"])


def test_export_unknown_script(cdb):
    with pytest.raises(export.ExportError, match="not found"):
        export.export_script(cdb, 404)


def test_export_all_returns_only_approved(cdb):
    approved = _approved_script(cdb)
    writer.run_script_job(cdb, {"brief": "y"}, gemini=FakeGemini(text_responses=[clean_script()]))
    out = export.export_all(cdb)
    assert list(out) == [export.export_key(approved, "The plans you never see")]


def test_export_key_and_slug():
    assert export.export_key(7, "Tonight's Plan, in pieces!") == "studio-7-tonight-s-plan-in-pieces"
    assert export.slugify("!!!") == "script"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_pull_approved_dry_run_against_local_fixture(cdb, real_spec, tmp_path):
    if not PULL_SCRIPT.exists():
        pytest.skip("pull-approved.mjs not present")
    target = tmp_path / "vo-scripts.json"
    shutil.copy(VO_SCRIPTS, target)
    before = target.read_bytes()
    script_id = _approved_script(cdb)
    exports = export.export_all(cdb)
    exports["vox2-guess"] = real_spec["videos"]["vox2-guess"]  # an existing key must be skipped without --force
    exports["bad key!"] = {"dir": "x"}
    fixture = tmp_path / "exports.json"
    fixture.write_text(json.dumps(exports))
    proc = subprocess.run(["node", str(PULL_SCRIPT), "--dry", "--from", str(fixture), "--file", str(target)],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    key = export.export_key(script_id, "The plans you never see")
    assert f"+ {key}" in proc.stdout and "= vox2-guess (exists" in proc.stdout and "! bad key!" in proc.stdout
    assert "Dry run: nothing written." in proc.stdout and target.read_bytes() == before


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_pull_approved_requires_env_without_from(tmp_path):
    if not PULL_SCRIPT.exists() or not VO_SCRIPTS.exists():
        pytest.skip("hyperframes project not present")
    target = tmp_path / "vo.json"
    shutil.copy(VO_SCRIPTS, target)
    proc = subprocess.run(["node", str(PULL_SCRIPT), "--dry", "--file", str(target)], capture_output=True, text=True,
                          timeout=30, env={"PATH": "/usr/bin:/bin:/opt/homebrew/bin"})
    assert proc.returncode == 1 and "WMV_BASE_URL" in proc.stderr


def test_store_get_script_includes_inputs(cdb):
    sid = store.create_script(cdb, "brief", inputs={"brief": "b"})
    assert store.get_script(cdb, sid)["inputs"] == {"brief": "b"}
