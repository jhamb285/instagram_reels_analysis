"""ideas_store: create/get/update/list, legacy hooks, permanent numbering, edges, outputs and stage."""
from __future__ import annotations

import json

import pytest

from reels_kg.wmv import ideas_store as store_
from reels_kg.wmv import store
from reels_kg.wmv.db import WMVDB

from .ideas_fixtures import build_mini_graph


def _legacy_idea(db: WMVDB, title: str = "Legacy idea") -> int:
    meta = {"pitch": "an old pitch", "hooks": {"A": "Hook A?", "B": "Hook B", "C": "Hook C"}, "format": "This-or-that"}
    return db.upsert_node("idea", title, body="x", status="new", source_file=store_.IDEA_SOURCE, meta=meta)


def test_should_create_a_numbered_idea_with_defaults(db: WMVDB) -> None:
    idea_id = store_.create_idea(db, "Where did the plan go?", pitch="It vanished.")

    idea = store_.get_idea(db, idea_id)

    assert (idea["number"], idea["code"], idea["content_type"], idea["stage"], idea["origin"]) == (
        1, "I-001", "either", "idea", "manual")


def test_should_reject_an_idea_without_a_title(db: WMVDB) -> None:
    with pytest.raises(store_.IdeaError):
        store_.create_idea(db, "  ")


def test_should_reject_a_bad_content_type(db: WMVDB) -> None:
    with pytest.raises(store_.IdeaError):
        store_.create_idea(db, "x", content_type="podcast")


def test_should_keep_the_title_unique_by_suffixing(db: WMVDB) -> None:
    store_.create_idea(db, "Same title")

    second = store_.create_idea(db, "Same title")

    assert store_.get_idea(db, second)["title"] == "Same title (2)"


def test_should_update_fields_and_report_whether_anything_changed(db: WMVDB) -> None:
    idea_id = store_.create_idea(db, "Idea", pitch="old")

    changed = store_.update_idea(db, idea_id, {"pitch": "new", "storyline": "ranking"})
    again = store_.update_idea(db, idea_id, {"pitch": "new"})

    assert (changed, again, store_.get_idea(db, idea_id)["storyline"]) == (True, False, "ranking")


def test_should_rename_an_idea_through_update(db: WMVDB) -> None:
    idea_id = store_.create_idea(db, "Old name")

    store_.update_idea(db, idea_id, {"title": "New name"})

    assert db.find_node("idea", "New name")["id"] == idea_id


def test_should_clear_a_field_when_patched_to_empty(db: WMVDB) -> None:
    idea_id = store_.create_idea(db, "Idea", notes="remember")

    store_.update_idea(db, idea_id, {"notes": ""})

    assert store_.get_idea(db, idea_id)["notes"] == ""


def test_should_refuse_to_update_an_unknown_field(db: WMVDB) -> None:
    idea_id = store_.create_idea(db, "Idea")

    with pytest.raises(store_.IdeaError):
        store_.update_idea(db, idea_id, {"colour": "red"})


def test_should_raise_for_a_node_that_is_not_an_idea(db: WMVDB) -> None:
    pillar = db.upsert_node("pillar", "Loss Aversion")

    with pytest.raises(store_.IdeaError):
        store_.get_idea(db, pillar)


# ── listing ──

def test_should_filter_the_list_by_type_stage_and_text(db: WMVDB) -> None:
    store_.create_idea(db, "Reel about plans", content_type="reel", pitch="plans die")
    store_.create_idea(db, "Carousel about nights", content_type="carousel", pillar="Social Proof")
    store_.create_idea(db, "Another carousel", content_type="carousel", stage="made")

    by_type = store_.list_ideas(db, {"content_type": "carousel"})
    by_stage = store_.list_ideas(db, {"stage": "made"})
    by_text = store_.list_ideas(db, {"q": "PLANS"})
    by_pillar = store_.list_ideas(db, {"pillar": "social proof"})

    assert (len(by_type), len(by_stage), [i["title"] for i in by_text], len(by_pillar)) == (
        2, 1, ["Reel about plans"], 1)


def test_should_filter_by_origin_and_series_and_format(db: WMVDB) -> None:
    store_.create_idea(db, "A", origin="reel", series="A", format="guess")
    store_.create_idea(db, "B", origin="manual", series="B", format="pick")

    hits = store_.list_ideas(db, {"origin": "reel", "series": "A", "format": "guess"})

    assert [i["title"] for i in hits] == ["A"]


def test_should_refuse_to_filter_by_an_unknown_key(db: WMVDB) -> None:
    with pytest.raises(store_.IdeaError):
        store_.list_ideas(db, {"colour": "red"})


def test_should_list_newest_number_first_and_respect_limit(db: WMVDB) -> None:
    for name in ("one", "two", "three"):
        store_.create_idea(db, name)

    listed = store_.list_ideas(db, limit=2)

    assert [i["number"] for i in listed] == [3, 2]


def test_should_not_list_killed_table_ideas(db: WMVDB) -> None:
    db.upsert_node("idea", "Killed one", status="killed", source_file="marketing/KILL.md")
    store_.create_idea(db, "Real one")

    assert [i["title"] for i in store_.list_ideas(db)] == ["Real one"]


def test_should_list_discover_ideas_without_a_number(db: WMVDB) -> None:
    _legacy_idea(db)

    listed = store_.list_ideas(db)

    assert (listed[0]["number"], listed[0]["origin"], listed[0]["stage"]) == (None, "discover", "idea")


# ── hooks ──

def test_should_convert_legacy_abc_hooks_on_read_without_rewriting(db: WMVDB) -> None:
    idea_id = _legacy_idea(db)
    before = db.get_node(idea_id)["meta_json"]

    hooks = store_.get_idea(db, idea_id)["hooks"]

    assert ([(h["id"], h["type"], h["line"]) for h in hooks], db.get_node(idea_id)["meta_json"] == before) == (
        [("a", "question", "Hook A?"), ("b", "behaviour", "Hook B"), ("c", "in_medias_res", "Hook C")], True)


def test_should_add_update_and_delete_hooks(db: WMVDB) -> None:
    idea_id = store_.create_idea(db, "Idea")

    added = store_.add_hook(db, idea_id, "First line", type="question")
    store_.update_hook(db, idea_id, added["id"], {"line": "Better line", "sub": "and a sub"})
    second = store_.add_hook(db, idea_id, "Second")
    store_.delete_hook(db, idea_id, added["id"])

    hooks = store_.get_idea(db, idea_id)["hooks"]
    assert ([(h["id"], h["line"]) for h in hooks], added["id"], second["id"]) == ([("b", "Second")], "a", "b")


def test_should_star_one_hook_and_clear_the_others(db: WMVDB) -> None:
    idea_id = store_.create_idea(db, "Idea", hooks=["x", "y"])

    store_.star_hook(db, idea_id, "a")
    hooks = store_.star_hook(db, idea_id, "b")

    assert [(h["id"], h.get("pick", False)) for h in hooks] == [("a", False), ("b", True)]


def test_should_refuse_a_hook_with_an_unknown_id_or_empty_line(db: WMVDB) -> None:
    idea_id = store_.create_idea(db, "Idea", hooks=["x"])

    with pytest.raises(store_.IdeaError):
        store_.update_hook(db, idea_id, "zz", {"line": "q"})
    with pytest.raises(store_.IdeaError):
        store_.add_hook(db, idea_id, "  ")


def test_should_keep_the_legacy_hook_dict_in_step_when_editing_a_discover_idea(db: WMVDB) -> None:
    idea_id = _legacy_idea(db)

    store_.update_hook(db, idea_id, "a", {"line": "Rewritten A"})

    meta = json.loads(db.get_node(idea_id)["meta_json"])
    assert (meta["hooks"]["A"], meta["hook_list"][0]["line"]) == ("Rewritten A", "Rewritten A")


def test_should_keep_hook_flags_built_and_pick(db: WMVDB) -> None:
    idea_id = store_.create_idea(db, "Idea", hooks=[{"line": "x", "built": True, "pick": True}])

    hook = store_.get_idea(db, idea_id)["hooks"][0]

    assert (hook["built"], hook["pick"]) == (True, True)


# ── numbering ──

def test_should_never_reuse_a_number_after_a_delete(db: WMVDB) -> None:
    first = store_.create_idea(db, "one")
    store_.create_idea(db, "two")
    store_.delete_idea(db, first)

    third = store_.create_idea(db, "three")

    assert store_.get_idea(db, third)["number"] == 3


def test_should_not_reuse_the_top_number_after_deleting_the_newest(db: WMVDB) -> None:
    store_.create_idea(db, "one")
    last = store_.create_idea(db, "two")
    store_.delete_idea(db, last)

    assert store_.get_idea(db, store_.create_idea(db, "three"))["number"] == 3


def test_should_continue_after_the_highest_existing_number_when_the_counter_is_missing(db: WMVDB) -> None:
    db.upsert_node("idea", "Manual number", source_file=store_.STORE_SOURCE, meta={"number": 41})

    assert store_.next_number(db) == 42


def test_should_assign_a_number_to_an_unnumbered_idea_once(db: WMVDB) -> None:
    idea_id = _legacy_idea(db)

    first = store_.assign_number(db, idea_id)
    second = store_.assign_number(db, idea_id)

    assert (first, second) == (1, 1)


# ── edges ──

def test_should_write_edges_for_names_that_match_nodes(db: WMVDB) -> None:
    g = build_mini_graph(db)

    idea_id = store_.create_idea(db, "Edge idea", pillar="Loss Aversion", emotion="Relief",
                                 persona="Last-to-Know Larry", angle="A4", format="This-or-that")

    edges = {(e["type"], e["dst"]) for e in db.conn.execute("SELECT * FROM edges WHERE src=?", (idea_id,))}
    assert edges == {("uses_psychology", g["P1"]), ("evokes_emotion", g["Relief"]),
                     ("targets_persona", g["larry"]), ("derived_from", g["A4"]), ("derived_from", g["fmt_ab"])}


def test_should_keep_unknown_names_as_plain_strings(db: WMVDB) -> None:
    build_mini_graph(db)

    idea_id = store_.create_idea(db, "Idea", pillar="Made-up pillar")

    assert (store_.get_idea(db, idea_id)["pillar"], db.conn.execute(
        "SELECT COUNT(*) FROM edges WHERE src=?", (idea_id,)).fetchone()[0]) == ("Made-up pillar", 0)


def test_should_replace_the_edge_when_the_field_changes(db: WMVDB) -> None:
    g = build_mini_graph(db)
    idea_id = store_.create_idea(db, "Idea", pillar="Loss Aversion")

    store_.update_idea(db, idea_id, {"pillar": "Social Proof"})

    dst = [e["dst"] for e in db.conn.execute("SELECT dst FROM edges WHERE src=? AND type='uses_psychology'", (idea_id,))]
    assert dst == [g["P2"]]


def test_should_link_a_reel_node_and_a_reference(db: WMVDB) -> None:
    store.ensure_schema(db)
    g = build_mini_graph(db)
    ref_id = store.upsert_ref(db, "https://instagram.com/reel/x", "instagram", meta={"reel_node_id": g["reel"]})
    idea_id = store_.create_idea(db, "From a reel")

    changed = store_.link_reel(db, idea_id, ref_id=ref_id)
    again = store_.link_reel(db, idea_id, ref_id=ref_id)

    idea = store_.get_idea(db, idea_id)
    assert (changed, again, idea["ref_id"], idea["source"]["reel_node"]["id"]) == (True, False, ref_id, g["reel"])


def test_should_link_a_reel_node_directly(db: WMVDB) -> None:
    g = build_mini_graph(db)
    idea_id = store_.create_idea(db, "From a reel")

    store_.link_reel(db, idea_id, reel_node_id=g["reel"])

    assert store_.get_idea(db, idea_id)["source"]["reel_node"]["title"] == "Some reel (abc)"


def test_should_refuse_to_link_a_node_that_is_not_a_reel(db: WMVDB) -> None:
    g = build_mini_graph(db)
    idea_id = store_.create_idea(db, "Idea")

    with pytest.raises(store_.IdeaError):
        store_.link_reel(db, idea_id, reel_node_id=g["P1"])


# ── outputs and stage ──

def test_should_record_an_output_mark_the_idea_made_and_number_it(db: WMVDB) -> None:
    idea_id = store_.create_idea(db, "Idea")

    out = store_.add_output(db, idea_id, "carousel", "a01-x", "dubai", "cream", "cover")

    assert (out["number"], out["label"], store_.get_idea(db, idea_id)["stage"]) == (1, "1.1", "made")
    assert out["legacy_code"] == "C-01" and out["seq"] == 1


def test_should_give_every_design_and_city_of_a_carousel_the_same_number(db: WMVDB) -> None:
    idea_id = store_.create_idea(db, "Idea")
    other = store_.create_idea(db, "Other")

    a = store_.add_output(db, idea_id, "carousel", "a01-x", "dubai", "cream")
    b = store_.add_output(db, idea_id, "carousel", "a01-x", "bangalore", "cream")
    c = store_.add_output(db, other, "carousel", "b02-y", "dubai", "cream")

    assert (a["number"], b["number"], c["number"]) == (1, 1, 2)


def test_should_use_the_library_catalogue_number_for_a_known_video(db: WMVDB) -> None:
    from reels_kg.wmv import library
    first = library.catalog()["items"][0]["file"]
    idea_id = store_.create_idea(db, "Idea")

    out = store_.add_output(db, idea_id, "video", first, design="screen-recording")

    assert out["number"] == store_.video_catalogue_numbers()[first]


def test_should_number_videos_in_the_order_the_library_wall_shows_them(db: WMVDB) -> None:
    catalog = {"kinds": {"full": "Full", "hook": "Hook"},
               "concepts": [{"id": "c1"}, {"id": "c2"}],
               "items": [{"file": "b.mp4", "concept": "c2", "kind": "full"},
                         {"file": "h2.mp4", "concept": "c1", "kind": "hook", "hook": "B"},
                         {"file": "h1.mp4", "concept": "c1", "kind": "hook", "hook": "A"},
                         {"file": "a.mp4", "concept": "c1", "kind": "full"}]}

    assert store_.video_catalogue_numbers(catalog) == {"a.mp4": 1, "h1.mp4": 2, "h2.mp4": 3, "b.mp4": 4}


def test_should_update_an_existing_output_instead_of_duplicating_it(db: WMVDB) -> None:
    idea_id = store_.create_idea(db, "Idea")
    store_.add_output(db, idea_id, "carousel", "a01-x", "dubai", "cream", "none")

    store_.add_output(db, idea_id, "carousel", "a01-x", "dubai", "cream", "all")

    outs = store_.list_outputs(db, idea_id)
    assert [(o["motion"], o["number"]) for o in outs] == [("all", 1)]


def test_should_refuse_an_unknown_output_kind(db: WMVDB) -> None:
    idea_id = store_.create_idea(db, "Idea")

    with pytest.raises(store_.IdeaError):
        store_.add_output(db, idea_id, "podcast", "x")


def test_should_move_the_stage_from_idea_to_scripted_to_made(db: WMVDB) -> None:
    store.ensure_schema(db)
    idea_id = store_.create_idea(db, "Idea")
    stages = [store_.refresh_stage(db, idea_id)]

    script_id = store.create_script(db, "idea", idea_id=idea_id)
    stages.append(store_.refresh_stage(db, idea_id))
    store_.add_output(db, idea_id, "video", "x.mp4", script_id=script_id)
    stages.append(store_.refresh_stage(db, idea_id))

    assert stages == ["idea", "scripted", "made"]


def test_should_never_demote_a_posted_idea(db: WMVDB) -> None:
    idea_id = store_.create_idea(db, "Idea", stage="posted")

    assert store_.refresh_stage(db, idea_id) == "posted"


def test_should_return_scripts_and_outputs_with_the_idea(db: WMVDB) -> None:
    store.ensure_schema(db)
    idea_id = store_.create_idea(db, "Idea")
    script_id = store.create_script(db, "idea", idea_id=idea_id, kind="carousel", city="dubai", label="v2")
    store.add_script_version(db, script_id, {"conceptTitle": "T"}, {}, None)
    store_.add_output(db, idea_id, "carousel", "a01-x", "dubai", "cream", script_id=script_id)

    idea = store_.get_idea(db, idea_id)

    assert ([(s["kind"], s["city"], s["label"], s["versions"]) for s in idea["scripts"]],
            [o["key"] for o in idea["outputs"]]) == ([("carousel", "dubai", "v2", 1)], ["a01-x"])


def test_should_cascade_outputs_and_keep_scripts_when_an_idea_is_deleted(db: WMVDB) -> None:
    store.ensure_schema(db)
    idea_id = store_.create_idea(db, "Idea")
    script_id = store.create_script(db, "idea", idea_id=idea_id)
    store_.add_output(db, idea_id, "video", "x.mp4")

    store_.delete_idea(db, idea_id)

    assert (store_.list_outputs(db), store.get_script(db, script_id)["idea_id"]) == ([], None)


def test_should_add_the_extra_columns_idempotently(db: WMVDB) -> None:
    store.ensure_schema(db)
    store.ensure_schema(db)

    cols = {r[1] for r in db.conn.execute("PRAGMA table_info(scripts)")}
    assert {"kind", "label"} <= cols


def test_should_default_script_kind_to_reel_and_filter_the_scripts_list(db: WMVDB) -> None:
    store.ensure_schema(db)
    store.create_script(db, "brief")
    store.create_script(db, "idea", kind="carousel")

    assert ([s["kind"] for s in store.list_scripts(db)], len(store.list_scripts(db, kind=None))) == (["reel"], 2)


def test_should_leave_carousel_scripts_out_of_the_export(db: WMVDB) -> None:
    from reels_kg.wmv import export
    store.ensure_schema(db)
    carousel = store.create_script(db, "idea", kind="carousel")
    store.add_script_version(db, carousel, {"slides": []}, {}, None, status="approved")

    assert export.export_all(db) == {}
