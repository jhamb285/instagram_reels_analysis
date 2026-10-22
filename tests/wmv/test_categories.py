"""Display categories: 15 stored node types shown as 7 categories plus filters/tags."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from reels_kg.wmv import auth, categories, taxonomy
from reels_kg.wmv.db import NODE_TYPES
from reels_kg.wmv.regroup import upsert_group
from reels_kg.wmv.routes import get_db, router


def test_should_place_every_stored_type_in_a_category_or_as_a_tag():
    unplaced = [t for t in NODE_TYPES if not categories.classify(t, {})[0] and t not in categories.TAG_ONLY_TYPES]

    assert unplaced == []


def test_should_show_seven_categories():
    assert [c.label for c in categories.CATEGORIES] == ["Content", "Angle", "Pillar", "Emotion", "Hook", "Format",
                                                        "Reel"]


@pytest.mark.parametrize("node_type, meta, expected", [
    ("pillar", {}, ("pillar", "")),
    ("live_hook", {}, ("hook", "live number")),
    ("idea", {}, ("content", "idea")),
    ("story_thread", {}, ("content", "thread")),
    ("script", {}, ("content", "script")),
    ("structure", {"kind": taxonomy.STORY_SHAPE}, ("format", "story shape")),
    ("structure", {"kind": taxonomy.HOOK}, ("format", "hook type")),
    ("structure", {}, ("format", "blueprint")),
    ("structure", {"kind": taxonomy.ATTENTION}, (None, "reel tag")),
    ("structure", {"kind": taxonomy.CTA}, (None, "reel tag")),
    ("format", {"kind": taxonomy.REEL_FORMAT}, ("format", "on screen")),
    ("format", {"kind": "interactive"}, ("format", "WMV series")),
    ("persona", {}, (None, "")),
    ("enemy", {}, (None, "")),
    ("style", {}, (None, "")),
])
def test_should_classify_stored_type(node_type, meta, expected):
    assert categories.classify(node_type, meta) == expected


def test_should_group_persona_under_filters_in_cleanup():
    assert categories.category_of_type("persona") == "Filters and tags"


def test_should_group_structure_under_format_in_cleanup():
    assert categories.category_of_type("structure") == "Format"


@pytest.fixture
def seeded(db):
    db.upsert_node("pillar", "FOMO")
    db.upsert_node("idea", "Lonely Lina's night out")
    db.upsert_node("script", "Why are you still in bed?")
    db.upsert_node("persona", "Last-to-Know Larry")
    upsert_group(db, "structure", next(g for g in taxonomy.STRUCTURE_GROUPS if g.kind == taxonomy.HOOK))
    upsert_group(db, "structure", next(g for g in taxonomy.STRUCTURE_GROUPS if g.kind == taxonomy.ATTENTION))
    db.conn.commit()
    return db


def test_should_count_ideas_and_scripts_together_as_content(seeded):
    counts = {c["key"]: c["count"] for c in categories.summary(seeded)["categories"]}

    assert (counts["content"], counts["format"], counts["pillar"]) == (2, 1, 1)


@pytest.fixture
def client(seeded):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: seeded
    app.dependency_overrides[auth.require_auth] = lambda: None
    return TestClient(app)


def test_should_add_category_to_graph_nodes(client):
    nodes = {n["title"]: (n["cat"], n["sub"]) for n in client.get("/wmv/api/graph").json()["nodes"]}

    assert nodes["Visual pattern interrupt"] == ("format", "hook type")


def test_should_add_category_to_node_detail(client, seeded):
    node_id = seeded.find_node("script", "Why are you still in bed?")["id"]

    node = client.get(f"/wmv/api/nodes/{node_id}").json()["node"]

    assert (node["cat"], node["sub"]) == ("content", "script")


def test_should_serve_categories_with_facets(client):
    data = client.get("/wmv/api/categories").json()

    assert [f["label"] for f in data["facets"]] == ["Why it works", "Who it's for", "Against", "How it's built"]
