"""Mind map clean-up: removing hides a node everywhere, survives re-imports, and restore undoes it."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from reels_kg.wmv import auth, cleanup
from reels_kg.wmv.routes import get_db, router


@pytest.fixture
def graph(db):
    pillar = db.upsert_node("pillar", "FOMO", body="Fear of missing out")
    angle = db.upsert_node("angle", "A1 · Vibes not tickets")
    persona = db.upsert_node("persona", "Last-to-Know Larry", status="new")
    db.upsert_edge(angle, pillar, "uses_psychology")
    db.upsert_edge(pillar, persona, "targets_persona")
    return {"pillar": pillar, "angle": angle, "persona": persona}


def _item(db, node_type, node_id):
    return next(i for i in cleanup.list_type(db, node_type)["items"] if i["id"] == node_id)


def test_should_hide_removed_node_from_mind_map(db, graph):
    cleanup.remove(db, [graph["pillar"]])

    assert graph["pillar"] not in {n["id"] for n in db.graph()["nodes"]}


def test_should_keep_node_removed_when_source_reimports_it_as_active(db, graph):
    cleanup.remove(db, [graph["pillar"]])

    db.upsert_node("pillar", "FOMO", status="active")

    assert db.get_node(graph["pillar"])["status"] == "rejected"


def test_should_restore_previous_status(db, graph):
    cleanup.remove(db, [graph["persona"]])

    cleanup.restore(db, [graph["persona"]])

    assert (db.get_node(graph["persona"])["status"], _item(db, "persona", graph["persona"])["removed"]) == ("new", False)


def test_should_let_source_reimport_update_status_after_restore(db, graph):
    cleanup.remove(db, [graph["pillar"]])
    cleanup.restore(db, [graph["pillar"]])

    db.upsert_node("pillar", "FOMO", status="active")

    assert db.get_node(graph["pillar"])["status"] == "active"


def test_should_not_count_second_removal_of_same_node(db, graph):
    cleanup.remove(db, [graph["pillar"]])

    assert cleanup.remove(db, [graph["pillar"]]) == 0


def test_should_list_links_of_each_node(db, graph):
    item = _item(db, "pillar", graph["pillar"])

    assert (item["links"], {link["type"] for link in item["linked"]}) == (2, {"angle", "persona"})


def test_should_drop_links_to_removed_nodes(db, graph):
    cleanup.remove(db, [graph["angle"]])

    assert _item(db, "pillar", graph["pillar"])["links"] == 1


def test_should_count_removed_per_type(db, graph):
    cleanup.remove(db, [graph["pillar"]])

    counts = {t["type"]: t for t in cleanup.type_counts(db)}

    assert (counts["pillar"]["shown"], counts["pillar"]["removed"]) == (0, 1)


def test_should_reject_unknown_type(db):
    with pytest.raises(ValueError, match="Unknown node type"):
        cleanup.list_type(db, "vibe")


def test_should_define_every_node_type():
    from reels_kg.wmv.db import NODE_TYPES

    assert set(cleanup.TYPE_INFO) == set(NODE_TYPES)


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[auth.require_auth] = lambda: None
    return TestClient(app)


def test_should_remove_and_restore_through_api(client, db, graph):
    removed = client.post("/wmv/api/cleanup/remove", json={"ids": [graph["angle"]]}).json()
    restored = client.post("/wmv/api/cleanup/restore", json={"ids": [graph["angle"]]}).json()

    assert (removed, restored) == ({"removed": 1}, {"restored": 1})


def test_should_return_400_for_unknown_type_through_api(client):
    assert client.get("/wmv/api/cleanup?type=vibe").status_code == 400


def test_should_reject_empty_id_list_through_api(client):
    assert client.post("/wmv/api/cleanup/remove", json={"ids": []}).status_code == 422
