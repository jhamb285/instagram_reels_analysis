import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "scripts"))

import fakes  # noqa: E402
import wmv_builder as wb  # noqa: E402


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """No test writes to the real ~/.kronus or sleeps."""
    monkeypatch.setattr(wb, "LOG_FILE", tmp_path / "builder.log")
    monkeypatch.setattr(wb, "RETRY_PAUSE_SECONDS", 0)
    monkeypatch.setattr(wb.time, "sleep", lambda s: None)
    wb._TAIL.clear()


@pytest.fixture()
def server():
    s = fakes.FakeServer()
    yield s
    s.close()


@pytest.fixture()
def env(tmp_path, server):
    root = fakes.make_project(tmp_path)
    runner = fakes.FakeRunner(root)
    opts = wb.Options(root=root, worker="testmac", state_root=tmp_path / "state",
                      brief_file=HERE.parents[1] / "scripts" / "wmv_builder_brief.md", lock_wait_s=0)
    lock = wb.HfLock(runner, path=tmp_path / "wmv-hf.lock", sleep=lambda s: None)
    api = wb.Api(server.base, "test-token")
    builder = wb.Builder(api, runner, opts, lock)
    return type("Env", (), {"root": root, "runner": runner, "opts": opts, "lock": lock, "api": api, "builder": builder,
                            "server": server, "tmp": tmp_path})()
