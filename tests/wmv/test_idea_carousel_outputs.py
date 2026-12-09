"""POST /api/ideas/{id}/outputs with kind "carousel": attach a carousel already in the library to an existing idea."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import config, ideas_store, library, reels, store
from reels_kg.wmv.db import WMVDB

from .content_helpers import mock_providers  # noqa: F401

BEARER = {"Authorization": "Bearer test-token-123"}
CID = "i21-dubai-going-out-wrapped"


@pytest.fixture
def libdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    lib = tmp_path / "library"
    slides = lib / "carousels" / CID / "dubai" / "wrapped-glow"
    slides.mkdir(parents=True)
    (slides / "01.jpg").write_bytes(b"jpg")
    (lib / "carousels" / CID / "dubai" / "meta.json").write_text(json.dumps({"id": CID, "title": "Wrapped"}))
    monkeypatch.setattr(config, "WMV_LIBRARY_DIR", lib)
    monkeypatch.setattr(config, "WMV_MEDIA_DIR", tmp_path / "media")
    library.clear_carousel_cache()
    return lib


@pytest.fixture
def client(wmv_config, mock_providers, libdir, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "WMV_WORKER", False)
    with TestClient(app, base_url="http://testserver") as c:
        yield c


@pytest.fixture
def ideas(client) -> dict:
    db = WMVDB(config.WMV_DB_PATH)
    store.ensure_schema(db)
    made = {k: ideas_store.create_idea(db, k, pitch="p", pillar="Identity", emotion="recognition", format="carousel",
                                       storyline="send-this") for k in ("wrapped", "other")}
    db.close()
    return made


def _post(client, idea_id: int, **body):
    return client.post(f"/wmv/api/ideas/{idea_id}/outputs", json={"kind": "carousel", **body}, headers=BEARER)


def test_should_attach_a_library_carousel_to_an_existing_idea(client, ideas) -> None:
    res = _post(client, ideas["wrapped"], carousel=CID, city="dubai", design="wrapped-glow")

    body = res.json()
    assert (res.status_code, body["kind"], body["key"], body["city"], body["design"], body["created"], body["stage"]) == (
        201, "carousel", CID, "dubai", "wrapped-glow", True, "made")


def test_should_return_the_existing_output_when_posted_again(client, ideas) -> None:
    first = _post(client, ideas["wrapped"], carousel=CID, city="dubai", design="wrapped-glow").json()

    res = _post(client, ideas["wrapped"], carousel=CID, city="dubai", design="wrapped-glow")

    assert (res.status_code, res.json()["id"], res.json()["created"]) == (200, first["id"], False)


def test_should_refuse_a_carousel_already_on_another_idea(client, ideas) -> None:
    _post(client, ideas["wrapped"], carousel=CID, city="dubai")

    res = _post(client, ideas["other"], carousel=CID, city="dubai")

    assert res.status_code == 409


def test_should_refuse_a_carousel_missing_from_the_library(client, ideas) -> None:
    res = _post(client, ideas["wrapped"], carousel="i99-not-there", city="dubai")

    assert res.status_code == 404


def test_should_refuse_a_style_with_no_slides(client, ideas) -> None:
    res = _post(client, ideas["wrapped"], carousel=CID, city="dubai", design="gig-radar")

    assert res.status_code == 404


def test_should_refuse_a_carousel_without_its_id(client, ideas) -> None:
    res = _post(client, ideas["wrapped"], city="dubai")

    assert res.status_code == 400


def test_should_refuse_a_carousel_without_a_city(client, ideas) -> None:
    res = _post(client, ideas["wrapped"], carousel=CID)

    assert res.status_code == 400


def test_should_mark_a_reel_done_once_its_idea_has_a_carousel(client, ideas) -> None:
    _post(client, ideas["wrapped"], carousel=CID, city="dubai", design="wrapped-glow")
    db = WMVDB(config.WMV_DB_PATH)
    idea = ideas_store.to_public(db.get_node(ideas["wrapped"]))
    outputs = [{"code": o["code"]} for o in ideas_store.list_outputs(db, ideas["wrapped"])]
    db.close()

    state = reels.done_state([{"code": idea["code"], "outputs": outputs}])

    assert (state["done"], state["done_idea"]) == (True, idea["code"])


@pytest.mark.parametrize("city", ["mumbai", "delhi"])
def test_should_attach_a_carousel_for_any_city_in_the_library_folder(client, ideas, libdir, city) -> None:
    folder = libdir / "carousels" / CID / city
    (folder / "wrapped-glow").mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({"id": CID, "title": "Wrapped"}))
    library.clear_carousel_cache()
    res = _post(client, ideas["wrapped"], carousel=CID, city=city, design="wrapped-glow")
    assert (res.status_code, res.json()["city"]) == (201, city)


def test_should_refuse_a_city_with_no_library_folder(client, ideas) -> None:
    res = _post(client, ideas["wrapped"], carousel=CID, city="chennai")
    assert res.status_code == 404


def test_should_refuse_a_malformed_city(client, ideas) -> None:
    res = _post(client, ideas["wrapped"], carousel=CID, city="../dubai")
    assert res.status_code in (400, 422)


def test_should_still_refuse_a_video_outside_dubai_and_bangalore(client, ideas) -> None:
    res = _post(client, ideas["wrapped"], kind="video", file="x.mp4", city="mumbai")
    assert res.status_code == 422
