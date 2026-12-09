"""scripts/backfill_ideas.py on a tiny library: counts, idempotence, dry run, orphan scripts, keys."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from reels_kg.wmv import carousel_studio, config, hook_scores, ideas_store, library, store
from reels_kg.wmv.db import WMVDB

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/backfill_ideas.py"
CID = "a01-busiest-night"


@pytest.fixture(scope="module")
def backfill():
    spec = importlib.util.spec_from_file_location("backfill_ideas", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


def _write(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def _spec(city: str) -> dict:
    return {"id": CID, "series": "A", "city": city, "title": "Which night is busiest", "angle": "A10",
            "pillar": "Curiosity Gap", "persona": "Last-to-Know Larry", "shape": "guess-reveal", "mechanic": "guess",
            "caption": f"Guess {city}'s busiest night.\n\nSend this.", "hooks": [
                {"id": "a", "type": "jab", "cover": f"Sunday beats Friday in {city}.", "sub": "Friday is third."},
                {"id": "b", "type": "guess", "cover": "Guess the busiest night.", "sub": None},
                {"id": "c", "type": "phone", "cover": "friday? in this traffic?", "sub": None}],
            "slides": [{"layout": "cover"}, {"layout": "ranking"}]}


def _render(lib: Path, city: str, design: str = "cream", motion: bool = False) -> None:
    folder = lib / "carousels" / CID / city
    _write(folder / "meta.json", {"id": CID, "city": city, "title": "Which night is busiest", "series": "A",
                                  "shape": "guess-reveal", "mechanic": "guess", "angle": "A10", "styles": [design],
                                  "slides": 2, "hooks": [], "caption": "c", "hashtags": []})
    for name in ("01.jpg", "02.jpg", "cover-a.jpg"):
        _write(folder / design / name, "jpg")
    if motion:
        _write(folder / design / "cover-a.mp4", "mp4")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backfill):
    lib = tmp_path / "lib"
    for city in ("dubai", "bangalore"):
        _write(lib / "carousel-specs" / f"{CID}.{city}.json", _spec(city))
    _render(lib, "dubai", motion=True)
    _render(lib, "bangalore")
    catalog = _write(tmp_path / "catalog.json", {
        "kinds": {"full": "Full", "hook": "Hook"},
        "concepts": [
            {"id": "c1", "code": "V2·1", "name": "Guess the number", "idea": "Guess then reveal.",
             "script": [{"say": "Guess how many."}, {"screen": "329"}, {"say": "Now you know."}],
             "hooks": [{"hook": "A", "line": "Guess it.", "built": True, "pick": True},
                       {"hook": "B", "line": "How many?", "built": False, "pick": False}]},
            {"id": "c2", "code": "V2·2", "name": "In pieces", "idea": "Torn plans.", "script": [{"say": "Pieces."}],
             "hooks": []}],
        "items": [{"file": "one.mp4", "concept": "c1", "style": "voxA", "kind": "full"},
                  {"file": "two.mp4", "concept": "c1", "style": "voxA", "kind": "hook", "hook": "A"},
                  {"file": "three.mp4", "concept": "c2", "style": "voxB", "kind": "full"}]})
    bank = _write(tmp_path / "bank.json", {"hooks": [
        {"id": "FST-1", "city": "dubai", "vo": "Guess the nights.", "slab1": "GUESS:", "slab2": "315.", "fact": "315 events",
         "when": "Oct", "visual": "rings", "emotion": "curiosity", "type": "guess"},
        {"id": "FST-2", "city": "bangalore", "vo": "Diwali plans.", "slab1": "", "slab2": "", "fact": "9 plans"}]})
    series = _write(tmp_path / "series.json", {"concepts": [
        {"id": "a01", "series": "A", "series_name": "City", "title": "Which night is busiest", "angle": "A10",
         "pillar": "Curiosity Gap", "persona": "Last-to-Know Larry", "shape": "guess-reveal", "mechanic": "guess",
         "styles": "bn / td", "date_bound": False, "premise": "City: weekday share"},
        {"id": "a02", "series": "A", "series_name": "City", "title": "When nights start", "angle": "A10",
         "pillar": "Contrast Effect", "persona": "", "shape": "guess-reveal", "mechanic": "guess",
         "styles": "bn / td", "date_bound": True, "premise": "City: start hour"}]})
    page = _write(tmp_path / "library.html",
                  '<!-- HOOK-SCORES:START --><script type="application/json" id="hook-scores">'
                  '{"guess it.": {"score": 70, "verdict": "OK", "weakest": "X", "checks": {}, "flags": []}}</script>'
                  "<!-- HOOK-SCORES:END -->")
    monkeypatch.setattr(config, "WMV_LIBRARY_DIR", lib)
    carousel_studio.clear_caches()
    db_path = tmp_path / "wmv.sqlite"
    opts = backfill.Options(db_path=db_path, library_dir=lib, specs_dirs=[lib / "carousel-specs"],
                            series_map=series, catalog=catalog, hook_bank=bank, page=page)
    yield opts
    carousel_studio.clear_caches()


def _db(opts) -> WMVDB:
    db = WMVDB(opts.db_path)
    db.migrate()
    return db


def _add_orphan_script(opts, with_ref: bool) -> int:
    db = _db(opts)
    store.ensure_schema(db)
    reel = db.upsert_node("reel", "Some reel")
    ref = store.upsert_ref(db, "https://instagram.com/reel/q", "instagram", meta={"reel_node_id": reel}) if with_ref else None
    sid = store.create_script(db, "brief", reference_id=ref)
    store.add_script_version(db, sid, {"conceptTitle": "Orphan idea", "lines": [{"say": "Hi there."}],
                                       "hooks": {"a": {"say": "Hook a", "on_screen": "A"}}}, {}, None)
    db.close()
    return sid


def test_should_create_ideas_scripts_and_outputs_from_a_small_library(backfill, world) -> None:
    result = backfill.execute(world, dry_run=False)

    after = result["after"]
    assert (after["ideas"], after["outputs_by_kind"], result["created"]["scripts"]) == (
        2 + 1 + 1 + 2 + 0, {"video": 3, "carousel": 2}, 2 + 2)


def test_should_split_ideas_by_type_and_stage(backfill, world) -> None:
    after = backfill.execute(world, dry_run=False)["after"]

    assert (after["ideas_by_type"], after["ideas_by_stage"]) == ({"reel": 4, "carousel": 2}, {"made": 3, "idea": 3})


def test_should_be_a_no_op_the_second_time(backfill, world) -> None:
    backfill.execute(world, dry_run=False)

    second = backfill.execute(world, dry_run=False)

    assert (second["created_total"], second["updated_total"]) == (0, 0)


def test_should_leave_the_database_untouched_on_a_dry_run(backfill, world) -> None:
    db = _db(world)
    store.ensure_schema(db)
    before = db.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
    db.close()

    result = backfill.execute(world, dry_run=True)

    db = _db(world)
    assert (result["created_total"] > 0, db.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0], before) == (
        True, 0, 0)
    db.close()


def test_should_not_create_a_database_file_on_a_dry_run(backfill, world) -> None:
    assert not world.db_path.exists()

    backfill.execute(world, dry_run=True)

    assert not world.db_path.exists()


def test_should_keep_concept_hooks_with_built_and_pick(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)

    idea = ideas_store.get_idea(db, ideas_store.find_by_key(db, "video-concept:c1"))

    assert [(h["id"], h["built"], h["pick"]) for h in idea["hooks"]] == [("a", True, True), ("b", False, False)]
    db.close()


def test_should_write_a_reel_script_that_is_not_queued_for_export(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)

    scripts = ideas_store.get_idea(db, ideas_store.find_by_key(db, "video-concept:c1"))["scripts"]

    assert [(s["kind"], s["status"], s["origin"], s["versions"]) for s in scripts] == [("reel", "exported", "idea", 1)]
    db.close()


def test_should_keep_screen_only_lines_in_the_concept_script(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)
    sid = ideas_store.get_idea(db, ideas_store.find_by_key(db, "video-concept:c1"))["scripts"][0]["id"]

    lines = store.get_script(db, sid)["draft"]["lines"]

    assert lines == [{"say": "Guess how many."}, {"on_screen": "329"}, {"say": "Now you know."}]
    db.close()


def test_should_number_videos_like_the_wall_and_link_them_to_their_concept(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)

    outs = {o["key"]: (o["number"], o["design"]) for o in ideas_store.list_outputs(db) if o["kind"] == "video"}

    assert outs == {"one.mp4": (1, "voxA"), "two.mp4": (2, "voxA"), "three.mp4": (3, "voxB")}
    db.close()


def test_should_build_the_carousel_idea_from_the_spec_with_cover_hooks(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)

    idea = ideas_store.get_idea(db, ideas_store.find_by_key(db, f"carousel:{CID}"))

    assert ((idea["series"], idea["storyline"], idea["format"], idea["angle"], idea["city_scope"]),
            [h["line"] for h in idea["hooks"]][:2]) == (
        ("A", "guess-reveal", "guess", "A10", "dubai,bangalore"),
        ["Sunday beats Friday in dubai.", "Guess the busiest night."])
    db.close()


def test_should_write_one_carousel_script_per_city_holding_the_spec(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)

    scripts = ideas_store.get_idea(db, ideas_store.find_by_key(db, f"carousel:{CID}"))["scripts"]

    assert sorted((s["kind"], s["city"], s["status"]) for s in scripts) == [
        ("carousel", "bangalore", "approved"), ("carousel", "dubai", "approved")]
    db.close()


def test_should_detect_motion_from_the_mp4s_and_share_one_carousel_number(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)

    outs = {o["city"]: (o["motion"], o["number"], o["label"]) for o in ideas_store.list_outputs(db)
            if o["kind"] == "carousel"}

    assert outs == {"dubai": ("cover", 1, "3.1"), "bangalore": ("none", 1, "3.2")}
    db.close()


def test_should_add_series_map_concepts_without_a_spec_as_ideas_and_adopt_the_spec_one(backfill, world) -> None:
    result = backfill.execute(world, dry_run=False)
    db = _db(world)

    keys = {i["external_key"] for i in ideas_store.list_ideas(db) if i["content_type"] == "carousel"}

    assert (keys, result["carousels"]) == ({f"carousel:{CID}", "carousel:a02"},
                                           {"with_spec": 1, "map_only": 1, "map_total": 2})
    db.close()


def test_should_turn_map_only_concepts_into_stage_idea_carousels(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)

    idea = ideas_store.get_idea(db, ideas_store.find_by_key(db, "carousel:a02"))

    assert (idea["stage"], idea["scripts"], idea["pitch"], idea["extra"]["date_bound"]) == (
        "idea", [], "City: start hour", True)
    db.close()


def test_should_turn_data_hooks_into_ideas_with_their_pick_state(backfill, world) -> None:
    db = _db(world)
    library.ensure_notes_schema(db)
    db.conn.execute("INSERT INTO library_notes(file, text, updated_at) VALUES('hookpick:FST-1', 'pick', 1)")
    db.conn.commit()
    db.close()

    backfill.execute(world, dry_run=False)

    db = _db(world)
    idea = ideas_store.get_idea(db, ideas_store.find_by_key(db, "datahook:FST-1"))
    assert (idea["format"], idea["pick"], idea["city_scope"], [h["line"] for h in idea["hooks"]],
            "315 events" in idea["notes"]) == ("data hook", "pick", "dubai", ["GUESS: 315.", "Guess the nights."], True)
    db.close()


def test_should_give_numbers_in_the_agreed_order(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)

    order = [i["external_key"] for i in sorted(ideas_store.list_ideas(db), key=lambda i: i["number"])]

    assert order == ["video-concept:c1", "video-concept:c2", f"carousel:{CID}", "carousel:a02",
                     "datahook:FST-1", "datahook:FST-2"]
    db.close()


def test_should_give_an_orphan_script_an_idea_and_link_it(backfill, world) -> None:
    sid = _add_orphan_script(world, with_ref=False)

    backfill.execute(world, dry_run=False)

    db = _db(world)
    idea = ideas_store.get_idea(db, ideas_store.find_by_key(db, f"script:{sid}"))
    assert (idea["title"], idea["origin"], idea["stage"], [s["id"] for s in idea["scripts"]],
            idea["hooks"][0]["line"]) == ("Orphan idea", "manual", "scripted", [sid], "Hook a")
    db.close()


def test_should_link_an_orphan_script_with_a_reference_to_its_reel(backfill, world) -> None:
    sid = _add_orphan_script(world, with_ref=True)

    backfill.execute(world, dry_run=False)

    db = _db(world)
    idea = ideas_store.get_idea(db, ideas_store.find_by_key(db, f"script:{sid}"))
    assert (idea["origin"], idea["source"]["reel_node"]["title"], idea["source"]["ref"]["status"]) == (
        "reel", "Some reel", "queued")
    db.close()


def test_should_stay_a_no_op_with_orphan_scripts(backfill, world) -> None:
    _add_orphan_script(world, with_ref=True)
    backfill.execute(world, dry_run=False)

    second = backfill.execute(world, dry_run=False)

    assert (second["created_total"], second["updated_total"]) == (0, 0)


def test_should_number_discover_ideas_oldest_first_after_everything_else(backfill, world) -> None:
    db = _db(world)
    for title in ("Older discovery", "Newer discovery"):
        db.upsert_node("idea", title, source_file=ideas_store.IDEA_SOURCE, status="new", meta={"pitch": "p"})
    db.conn.execute("UPDATE nodes SET created_at='2026-01-01T00:00:00Z' WHERE title='Older discovery'")
    db.conn.execute("UPDATE nodes SET created_at='2026-02-01T00:00:00Z' WHERE title='Newer discovery'")
    db.conn.commit()
    db.close()

    backfill.execute(world, dry_run=False)

    db = _db(world)
    numbers = {i["title"]: (i["number"], i["origin"]) for i in ideas_store.list_ideas(db)}
    assert (numbers["Older discovery"], numbers["Newer discovery"]) == ((7, "discover"), (8, "discover"))
    db.close()


def test_should_not_overwrite_what_the_user_edited(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)
    idea_id = ideas_store.find_by_key(db, "video-concept:c2")
    ideas_store.update_idea(db, idea_id, {"pitch": "My own pitch", "title": "My own title"})
    db.close()

    second = backfill.execute(world, dry_run=False)

    db = _db(world)
    idea = ideas_store.get_idea(db, idea_id)
    assert ((idea["pitch"], idea["title"]), second["updated_total"]) == (("My own pitch", "My own title"), 0)
    db.close()


def test_should_import_the_hook_score_blob(backfill, world) -> None:
    result = backfill.execute(world, dry_run=False)

    db = _db(world)
    assert (result["created"]["hook_scores"], hook_scores.get(db, "Guess it.")["score"]) == (1, 70)
    db.close()


def test_should_report_a_missing_hook_score_page_instead_of_failing(backfill, world) -> None:
    world.page = world.page.with_name("missing.html")

    result = backfill.execute(world, dry_run=False)

    assert result["notes"] and result["after"]["hook_scores"] == result["created"].get("hook_scores_rescored", 0)


def test_should_load_the_packaged_series_map_with_56_concepts() -> None:
    data = json.loads((Path(config.__file__).parent / "carousel_series_map.json").read_text(encoding="utf-8"))

    assert (len(data["concepts"]), len({c["id"] for c in data["concepts"]})) == (56, 56)


def test_should_keep_a_site_written_carousel_with_its_own_idea(backfill, world) -> None:
    site_id = "i10-comment-your-area"
    db = _db(world)
    store.ensure_schema(db)
    idea_id = ideas_store.create_idea(db, "Comment your area", origin="manual", content_type="carousel")
    script_id = store.create_script(db, "idea", idea_id=idea_id, city="dubai", created_via="web", kind="carousel")
    store.add_script_version(db, script_id, {**_spec("dubai"), "id": site_id}, {}, None)
    db.close()
    folder = world.library_dir / "carousels" / site_id / "dubai"
    _write(folder / "meta.json", {"id": site_id, "city": "dubai", "title": "Comment your area", "series": "I",
                                  "styles": ["night-flyer"], "slides": 2, "hooks": [], "caption": "c", "hashtags": []})
    for name in ("01.jpg", "02.jpg", "cover-a.jpg", "01.mp4", "02.mp4", "cover-a.mp4"):
        _write(folder / "night-flyer" / name, "x")
    _write(world.library_dir / "carousel-specs" / f"{site_id}.dubai.json", {**_spec("dubai"), "id": site_id})
    carousel_studio.clear_caches()

    backfill.execute(world, dry_run=False)
    backfill.execute(world, dry_run=False)
    db = _db(world)

    assert ideas_store.find_by_key(db, f"carousel:{site_id}") is None
    outs = [o for o in ideas_store.list_outputs(db) if o["key"] == site_id]
    assert [(o["idea_id"], o["script_id"], o["city"], o["design"]) for o in outs] == [(idea_id, script_id, "dubai", "night-flyer")]
    assert len([i for i in ideas_store.list_ideas(db) if i["title"].startswith("Comment your area")]) == 1
    db.close()
