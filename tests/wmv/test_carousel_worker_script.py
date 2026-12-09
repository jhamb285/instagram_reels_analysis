"""scripts/carousel_render_worker.py: the spec comes from the site, the lint text survives, {spec} fills the command."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/carousel_render_worker.py"


@pytest.fixture(scope="module")
def worker():
    spec = importlib.util.spec_from_file_location("carousel_render_worker", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


class FakeApi:
    def __init__(self, spec):
        self.spec = spec

    def get_spec(self, sid, city):
        return self.spec


def test_spec_from_the_site_is_written_as_id_city_json(worker, tmp_path):
    path, spec = worker.fetch_spec(FakeApi({"id": "i10-x", "slides": []}), "i10-x", "dubai", tmp_path / "spec")
    assert path.name == "i10-x.dubai.json" and json.loads(path.read_text())["id"] == "i10-x" and spec["slides"] == []


def test_local_kit_file_is_the_fallback(worker, tmp_path, monkeypatch):
    monkeypatch.setenv("WMV_CAROUSEL_KIT", str(tmp_path / "kit"))
    (tmp_path / "kit" / "specs").mkdir(parents=True)
    (tmp_path / "kit" / "specs" / "a01-x.dubai.json").write_text('{"id": "a01-x"}')
    path, spec = worker.fetch_spec(FakeApi(None), "a01-x", "dubai", tmp_path / "spec")
    assert spec == {"id": "a01-x"} and path.is_file()
    with pytest.raises(worker.WorkerError):
        worker.fetch_spec(FakeApi(None), "a02-none", "dubai", tmp_path / "spec")


def test_default_command_renders_the_downloaded_spec(worker, tmp_path):
    argv = worker.build_argv(worker.DEFAULT_RENDER_CMD, tmp_path, "i10-x", "dubai", "type-led", "none", tmp_path / "out",
                             tmp_path / "spec" / "i10-x.dubai.json")
    assert str(tmp_path / "spec" / "i10-x.dubai.json") in argv and not any("/specs/" in a for a in argv)


def test_lint_findings_reach_the_error_text(worker):
    text = worker.failure_text("$.slides[2].headline: 11 words; limit is 9\n$.hooks: exactly 3", "lint failed: fix the spec before rendering", 1)
    assert text.startswith("lint failed: $.slides[2].headline") and "exactly 3" in text
    assert worker.failure_text("", "Traceback...boom", 1).endswith("boom")
