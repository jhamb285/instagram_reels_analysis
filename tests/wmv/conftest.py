from __future__ import annotations

from pathlib import Path

import pytest

from reels_kg.wmv import config
from reels_kg.wmv.db import WMVDB
from reels_kg.wmv.ingest_md import Sources, V1_FRAMEWORK


@pytest.fixture
def db(tmp_path: Path) -> WMVDB:
    database = WMVDB(tmp_path / "wmv-test.sqlite")
    database.migrate()
    yield database
    database.close()


@pytest.fixture(scope="session")
def sources() -> Sources:
    src = Sources()
    if not (src.marketing_root / V1_FRAMEWORK).exists() or not (src.hyperframes_root / "videos").exists():
        pytest.skip("real WMV marketing/hyperframes sources are not on this machine")
    return src


@pytest.fixture(scope="session")
def ingested(tmp_path_factory: pytest.TempPathFactory, sources: Sources) -> tuple[WMVDB, dict]:
    from reels_kg.wmv.ingest_md import ingest_all

    database = WMVDB(tmp_path_factory.mktemp("ingest") / "wmv.sqlite")
    report = ingest_all(database, sources)
    yield database, report
    database.close()


@pytest.fixture
def read_source(sources: Sources):
    def _read(*parts: str) -> str:
        return Path(sources.marketing_root, *parts).read_text(encoding="utf-8")
    return _read


@pytest.fixture
def wmv_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Isolated config: temp DB, known password, known API token, cookies over http."""
    import bcrypt
    from reels_kg.wmv import auth

    monkeypatch.setattr(config, "WMV_DB_PATH", tmp_path / "api.sqlite")
    monkeypatch.setattr(config, "WMV_LOGIN_HASH", bcrypt.hashpw(b"correct horse", bcrypt.gensalt(4)).decode())
    monkeypatch.setattr(config, "WMV_API_TOKEN", "test-token-123")
    monkeypatch.setattr(config, "WMV_SESSION_SECRET", "test-secret")
    monkeypatch.setattr(config, "WMV_COOKIE_SECURE", False)
    auth.login_limiter.reset()
    yield config
    auth.login_limiter.reset()
