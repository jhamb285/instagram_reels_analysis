"""Recovered scripts: import into the backfilled scripts, silent stretches, the wall reading the database, coverage,
and the idea_breakdown job."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import config, coverage, idea_jobs, ideas_store, jobs, library, recovered, script_ops, script_timing, store
from reels_kg.wmv.db import WMVDB

from .content_helpers import FakeGemini, mock_providers  # noqa: F401

BEARER = {"Authorization": "Bearer test-token-123"}
API = "/wmv/api"
FILE_A = "WMV_Explainer_dubai.mp4"
FILE_B = "WMV_Explainer_dubai_hookA.mp4"


def explainer_file(concept: str = "chow") -> dict:
    """A small file in the shape of the real chow.json: an on-screen-only line between two voiced ones."""
    return {
        "concept": concept, "build_key": "explainer", "project_dir": "videos/WMV_Explainer", "voice": "alice",
        "music": "bed", "duration_s": 12.0,
        "lines": [
            {"n": 1, "say": "Where do tonight's plans live?", "on_screen": "TONIGHT?", "visual": "A giant slab.",
             "voiced": True, "at": 0.3, "dur": 2.48},
            {"n": 2, "say": "", "on_screen": "EVERYWHERE.", "visual": "Tiles land.", "voiced": False, "at": 3.175,
             "dur": 5.955, "unplaced_manifest_audio": "l02.mp3"},
            {"n": 3, "say": "Over two thousand venues.", "caption": "2000+ venues.", "on_screen": "2000+",
             "visual": "A wall of rings.", "voiced": True, "at": 8.56, "dur": 3.4, "on_screen_B": "TWO THOUSAND"}],
        "hooks": {"A": {"say": "Guess how many venues are in Dubai.", "on_screen": "GUESS: / 329", "visual": "Rings fill.",
                        "format": "question", "voiced": True, "built": True, "frames": 194},
                  "B": {"say": "A map that reads stories.", "on_screen": "A MAP.", "visual": "Posters fly in.",
                        "format": "familiar-object", "voiced": True, "frames": 139}},
        "outputs": {FILE_A: {"cut": "full", "hook": None, "city": "dubai", "style": "maxtype"},
                    FILE_B: {"cut": "hook", "hook": "A", "city": "dubai"},
                    "WMV_Explainer_missing.mp4": {"cut": "hook", "hook": "C", "city": "dubai"}},
        "silent_gaps": [{"from": 2.78, "to": 8.56, "what_is_on_screen": "tiles"}], "storyboards": ["sb/A.html"],
        "sources": ["vo-scripts.json"], "notes": ["note"], "mystery": {"kept": True}}


@pytest.fixture
def libdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    lib = tmp_path / "library"
    lib.mkdir()
    monkeypatch.setattr(config, "WMV_LIBRARY_DIR", lib)
    monkeypatch.setattr(config, "WMV_MEDIA_DIR", tmp_path / "media")
    monkeypatch.setattr(library, "CAROUSEL_SCAN_TTL", 0.0)
    library.clear_carousel_cache()
    yield lib
    library.clear_carousel_cache()


@pytest.fixture
def db(tmp_path: Path, libdir: Path) -> WMVDB:
    database = WMVDB(tmp_path / "recovered.sqlite")
    store.ensure_schema(database)
    yield database
    database.close()


def make_backfilled_idea(db: WMVDB, concept: str = "chow", hooks: list[dict] | None = None) -> tuple[int, int]:
    """An idea with its backfilled script (say lines only) and two registered pieces, as the backfill leaves them."""
    idea = ideas_store.create_idea(
        db, "How it works", external_key=f"video-concept:{concept}", content_type="reel",
        hooks=hooks if hooks is not None else [{"id": "a", "line": "Guess how many venues are in Dubai.", "built": False},
                                               {"id": "z", "line": "A hook only the idea has."}])
    script = store.create_script(db, "idea", idea_id=idea, created_via="backfill", kind="reel", label="backfill")
    store.add_script_version(db, script, {"conceptTitle": "How it works", "hooks": {"a": {"say": "Old hook."}},
                                          "lines": [{"say": "Where do tonight's plans live?"}, {"say": "Over two thousand venues."}]},
                             {}, "voxA", status="exported")
    for name in (FILE_A, FILE_B):
        ideas_store.add_output(db, idea, "video", name, design="voxA", script_id=script)
    return idea, script


def import_chow(db: WMVDB, data: dict | None = None) -> recovered.Outcome:
    return recovered.import_file(db, data or explainer_file())


def latest(db: WMVDB, script_id: int) -> dict:
    return store.get_script(db, script_id)["versions"][-1]


# ── import ──

def test_should_fill_on_screen_text_visuals_and_voiced_flags(db: WMVDB) -> None:
    _, script = make_backfilled_idea(db)

    import_chow(db)

    lines = latest(db, script)["draft"]["lines"]
    assert [(ln["on_screen"], ln["visual"], ln["voiced"]) for ln in lines] == [
        ("TONIGHT?", "A giant slab.", True), ("EVERYWHERE.", "Tiles land.", False), ("2000+", "A wall of rings.", True)]


def test_should_keep_the_on_screen_only_line_and_the_timings(db: WMVDB) -> None:
    _, script = make_backfilled_idea(db)

    import_chow(db)

    line = latest(db, script)["draft"]["lines"][1]
    assert (line["say"], line["at"], line["dur"]) == ("", 3.175, 5.955)


def test_should_keep_unknown_keys_and_looks_instead_of_dropping_them(db: WMVDB) -> None:
    _, script = make_backfilled_idea(db)

    import_chow(db)

    draft = latest(db, script)["draft"]
    assert (draft["lines"][1]["extra"], draft["recovered"]["looks"], draft["recovered"]["extra"]) == (
        {"n": 2, "unplaced_manifest_audio": "l02.mp3"}, {"B": ["", "", "TWO THOUSAND"]}, {"mystery": {"kept": True}})


def test_should_mark_the_version_as_recovered_and_set_the_build_key(db: WMVDB) -> None:
    _, script = make_backfilled_idea(db)

    import_chow(db)

    stored = store.get_script(db, script)
    assert (latest(db, script)["guardrail_report"]["origin"], stored["draft"]["_origin"], stored["build_key"],
            stored["status"]) == ("recovered", "recovered", "explainer", "exported")


def test_should_be_a_no_op_the_second_time(db: WMVDB) -> None:
    idea, script = make_backfilled_idea(db)
    import_chow(db)
    before = (len(store.get_script(db, script)["versions"]), ideas_store.get_idea(db, idea)["hooks"])

    second = import_chow(db)

    assert (second.status, second.changed, len(store.get_script(db, script)["versions"]),
            ideas_store.get_idea(db, idea)["hooks"]) == ("unchanged", False, *before)


def test_should_write_a_new_version_when_the_file_changed(db: WMVDB) -> None:
    _, script = make_backfilled_idea(db)
    import_chow(db)
    changed = explainer_file()
    changed["lines"][0]["on_screen"] = "TONIGHT, WHERE?"

    outcome = import_chow(db, changed)

    assert (outcome.status, latest(db, script)["version"], latest(db, script)["draft"]["lines"][0]["on_screen"]) == (
        "imported", 3, "TONIGHT, WHERE?")


def test_should_not_overwrite_a_script_a_person_edited(db: WMVDB) -> None:
    _, script = make_backfilled_idea(db)
    script_ops.save_edit(db, script, {"conceptTitle": "Mine", "lines": [{"say": "My own line."}], "hooks": {}})

    outcome = import_chow(db)

    assert (outcome.status, "edited by a person" in outcome.reason, latest(db, script)["draft"]["lines"][0]["say"],
            len(store.get_script(db, script)["versions"])) == ("skipped", True, "My own line.", 2)


def test_should_not_overwrite_when_a_person_edits_after_an_import(db: WMVDB) -> None:
    _, script = make_backfilled_idea(db)
    import_chow(db)
    draft = copy.deepcopy(latest(db, script)["draft"])
    draft["lines"][0]["say"] = "Where do plans live tonight?"
    script_ops.save_edit(db, script, draft)

    outcome = import_chow(db)

    assert (outcome.status, latest(db, script)["draft"]["lines"][0]["say"]) == ("skipped", "Where do plans live tonight?")


def test_should_keep_recovered_data_when_a_person_saves_an_edit(db: WMVDB) -> None:
    _, script = make_backfilled_idea(db)
    import_chow(db)
    draft = copy.deepcopy(latest(db, script)["draft"])
    draft["lines"][0]["say"] = "Where do plans live tonight?"

    script_ops.save_edit(db, script, draft)

    assert latest(db, script)["draft"]["recovered"]["build_key"] == "explainer"


def test_should_skip_with_a_reason_when_the_idea_is_missing(db: WMVDB) -> None:
    outcome = import_chow(db, explainer_file("nothere"))

    assert (outcome.status, outcome.reason) == ("skipped", "no idea for this concept")


def test_should_skip_when_the_idea_has_no_backfilled_script(db: WMVDB) -> None:
    ideas_store.create_idea(db, "How it works", external_key="video-concept:chow")

    outcome = import_chow(db)

    assert (outcome.status, outcome.reason) == ("skipped", "the idea has no backfilled script")


# ── hooks ──

def test_should_fill_existing_hooks_and_add_missing_ones_without_deleting(db: WMVDB) -> None:
    idea, _ = make_backfilled_idea(db)

    outcome = import_chow(db)

    hooks = {h["id"]: h for h in ideas_store.get_idea(db, idea)["hooks"]}
    assert (sorted(hooks), hooks["a"]["sub"], hooks["a"]["visual"], hooks["a"]["format"], hooks["a"]["built"],
            hooks["b"]["line"], hooks["b"]["built"], hooks["z"]["line"], outcome.hooks_added, outcome.hooks_filled) == (
        ["a", "b", "z"], "GUESS: / 329", "Rings fill.", "question", True, "A map that reads stories.", True,
        "A hook only the idea has.", ["b"], ["a"])


def test_should_not_overwrite_a_hook_a_person_filled(db: WMVDB) -> None:
    idea, _ = make_backfilled_idea(db, hooks=[{"id": "a", "line": "Guess how many venues are in Dubai.", "sub": "MY SLAB",
                                                "visual": "my picture", "built": True}])

    import_chow(db)

    hook = ideas_store.get_idea(db, idea)["hooks"][0]
    assert (hook["sub"], hook["visual"], hook["format"]) == ("MY SLAB", "my picture", "question")


def test_should_leave_a_hook_alone_when_its_line_differs_from_the_video(db: WMVDB) -> None:
    idea, _ = make_backfilled_idea(db, hooks=[{"id": "a", "line": "Something else entirely."}])

    outcome = import_chow(db)

    hook = ideas_store.get_idea(db, idea)["hooks"][0]
    assert (hook["line"], hook.get("sub"), outcome.hooks_filled, any("hook a" in n for n in outcome.notes)) == (
        "Something else entirely.", "", [], True)


# ── outputs ──

def test_should_give_the_pieces_cut_hook_city_and_the_imported_version(db: WMVDB) -> None:
    idea, script = make_backfilled_idea(db)

    outcome = import_chow(db)

    rows = {o["key"]: o for o in ideas_store.list_outputs(db, idea)}
    assert ([(o["cut"], o["hook_id"], o["city"], o["script_version"]) for o in (rows[FILE_A], rows[FILE_B])],
            outcome.version) == ([("full", "", "dubai", 2), ("hook", "A", "dubai", 2)], 2)


def test_should_list_files_that_are_not_registered_without_creating_them(db: WMVDB) -> None:
    idea, _ = make_backfilled_idea(db)

    outcome = import_chow(db)

    assert (outcome.unregistered, len(ideas_store.list_outputs(db, idea))) == (["WMV_Explainer_missing.mp4"], 2)


def test_should_not_touch_the_piece_number_when_filling_a_piece(db: WMVDB) -> None:
    idea, _ = make_backfilled_idea(db)
    before = {o["key"]: o["code"] for o in ideas_store.list_outputs(db, idea)}

    import_chow(db)

    assert {o["key"]: o["code"] for o in ideas_store.list_outputs(db, idea)} == before


# ── idea 864: the approved wording stays ──

APPROVED = [{"say": "Where do tonight's plans live!"}, {"say": "Nobody is coming."}, {"say": "Over two thousand venues."}]


def make_approved_idea(db: WMVDB, lines: list[dict], title: str = "The Ten Second Friday Test") -> tuple[int, int]:
    idea = ideas_store.create_idea(db, title, content_type="reel")
    db.conn.execute("UPDATE nodes SET id=864 WHERE id=?", (idea,))
    db.conn.commit()
    script = store.create_script(db, "idea", idea_id=864, created_via="web", kind="reel")
    store.add_script_version(db, script, {"conceptTitle": title, "lines": copy.deepcopy(lines), "hooks": {}}, {}, "voxA",
                             status="approved")
    return 864, script


def file_864() -> dict:
    data = explainer_file("idea-864")
    data["lines"][1] = {"n": 2, "say": "Nobody is coming.", "on_screen": "0 guests", "visual": "A slip.", "voiced": True,
                        "at": 3.0, "dur": 2.0}
    data["outputs"] = {}
    return data


def test_should_keep_the_approved_wording_and_add_timings_and_on_screen_text(db: WMVDB) -> None:
    _, script = make_approved_idea(db, APPROVED)

    outcome = recovered.import_file(db, file_864())

    lines = latest(db, script)["draft"]["lines"]
    assert (outcome.status, [ln["say"] for ln in lines], [(ln["on_screen"], ln["at"], ln["voiced"]) for ln in lines]) == (
        "imported", [ln["say"] for ln in APPROVED], [("TONIGHT?", 0.3, True), ("0 guests", 3.0, True), ("2000+", 8.56, True)])


def test_should_keep_an_approved_script_approved_and_import_only_once(db: WMVDB) -> None:
    _, script = make_approved_idea(db, APPROVED)
    recovered.import_file(db, file_864())

    second = recovered.import_file(db, file_864())

    assert (second.status, store.get_script(db, script)["status"], len(store.get_script(db, script)["versions"])) == (
        "unchanged", "approved", 2)


def test_should_not_fill_an_on_screen_text_the_approved_script_already_has(db: WMVDB) -> None:
    lines = copy.deepcopy(APPROVED)
    lines[0]["on_screen"] = "MY SLAB"
    _, script = make_approved_idea(db, lines)

    recovered.import_file(db, file_864())

    assert latest(db, script)["draft"]["lines"][0]["on_screen"] == "MY SLAB"


def test_should_skip_idea_864_when_the_lines_do_not_match_one_to_one(db: WMVDB) -> None:
    _, script = make_approved_idea(db, APPROVED[:2])

    outcome = recovered.import_file(db, file_864())

    assert (outcome.status, "one to one" in outcome.reason, len(store.get_script(db, script)["versions"])) == ("skipped", True, 1)


def test_should_skip_idea_864_when_the_node_is_a_different_idea(db: WMVDB) -> None:
    make_approved_idea(db, APPROVED, title="Something unrelated")

    outcome = recovered.import_file(db, file_864())

    assert (outcome.status, "not the idea" in outcome.reason) == ("skipped", True)


# ── shipped files ──

def test_should_ship_all_nineteen_recovered_files_inside_the_package() -> None:
    files = recovered.load_files()

    assert (len(files), "idea-864" in {f["concept"] for f in files}) == (19, True)


def test_should_build_a_draft_with_the_draft_shape_for_every_shipped_file() -> None:
    for data in recovered.load_files():
        draft = recovered.build_draft(data, {"conceptTitle": "T"})
        assert all({"say", "on_screen", "visual", "voiced", "at", "dur"} <= set(ln) for ln in draft["lines"]), data["concept"]
        assert all(set(h) >= {"say", "on_screen", "visual", "format", "voiced"} for h in draft["hooks"].values()), data["concept"]


# ── silent stretches ──

def test_should_find_one_silent_stretch_in_the_explainer_shape() -> None:
    result = script_timing.analyse(explainer_file()["lines"], {"duration_s": 12.0})

    assert result == {"timed": True, "runtime_s": 12.0, "silences": [{"from": 2.78, "to": 8.56}]}


def test_should_not_estimate_silences_for_a_draft_without_timings() -> None:
    result = script_timing.analyse([{"say": "One."}, {"say": "Two."}])

    assert result == {"timed": False, "runtime_s": None, "silences": []}


def test_should_not_call_a_draft_timed_when_a_voiced_line_has_no_timing() -> None:
    lines = [{"say": "One.", "at": 0.0, "dur": 1.0}, {"say": "Two."}]

    assert script_timing.analyse(lines)["timed"] is False


def test_should_ignore_gaps_under_two_and_a_half_seconds() -> None:
    lines = [{"say": "One.", "at": 0.0, "dur": 1.0, "voiced": True}, {"say": "Two.", "at": 3.4, "dur": 1.0, "voiced": True}]

    assert script_timing.analyse(lines)["silences"] == []


def test_should_report_a_leading_stretch_before_the_first_voice() -> None:
    lines = [{"say": "One.", "at": 3.0, "dur": 1.0, "voiced": True}]

    assert script_timing.analyse(lines)["silences"] == [{"from": 0.0, "to": 3.0}]


# ── API ──

@pytest.fixture
def client(wmv_config, mock_providers, libdir, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "WMV_WORKER", False)
    with TestClient(app, base_url="http://testserver") as c:
        yield c


def api_db() -> WMVDB:
    database = WMVDB(config.WMV_DB_PATH)
    store.ensure_schema(database)
    return database


def test_should_expose_silences_and_runtime_on_the_script_and_the_idea(client) -> None:
    database = api_db()
    idea, script = make_backfilled_idea(database)
    import_chow(database)
    database.close()

    got = client.get(f"{API}/scripts/{script}", headers=BEARER).json()
    summary = client.get(f"{API}/ideas/{idea}", headers=BEARER).json()["scripts"][0]

    assert ([(g["from"], g["to"]) for g in got["silences"]], got["runtime_s"], got["timed"], summary["silences"],
            summary["build_key"]) == ([(2.78, 8.56)], 12.0, True, [{"from": 2.78, "to": 8.56}], "explainer")


def test_should_say_untimed_for_a_script_without_timings(client) -> None:
    database = api_db()
    _, script = make_backfilled_idea(database)
    database.close()

    got = client.get(f"{API}/scripts/{script}", headers=BEARER).json()

    assert (got["silences"], got["runtime_s"], got["timed"]) == ([], None, False)


# ── Library wall reads the database ──

def wall_concept(db: WMVDB, concept_id: str) -> dict:
    return next(c for c in library.wall(db)["concepts"] if c["id"] == concept_id)


def test_should_show_the_database_script_on_the_wall_for_a_catalogue_concept(db: WMVDB) -> None:
    make_backfilled_idea(db)
    import_chow(db)

    concept = wall_concept(db, "chow")

    assert (concept["script_source"], [(ln["say"], ln["on_screen"], ln["voiced"]) for ln in concept["script"]],
            concept["silences"], concept["recovered"]) == (
        "database", [("Where do tonight's plans live?", "TONIGHT?", True), ("", "EVERYWHERE.", False),
                     ("Over two thousand venues.", "2000+", True)], [{"from": 2.78, "to": 8.56}], True)


def test_should_show_the_ideas_hooks_with_their_slab_on_the_wall(db: WMVDB) -> None:
    make_backfilled_idea(db)
    import_chow(db)

    hooks = {h["hook"]: h for h in wall_concept(db, "chow")["hooks"]}

    assert (hooks["A"]["on_screen"], hooks["A"]["built"], hooks["B"]["line"]) == (
        "GUESS: / 329", True, "A map that reads stories.")


def test_should_fall_back_to_the_catalogue_when_the_concept_has_no_script(db: WMVDB) -> None:
    concept = wall_concept(db, "chow")

    assert (concept["script_source"], len(concept["script"]) > 0) == ("catalogue", True)


def test_should_pick_up_an_edit_made_on_the_site(db: WMVDB) -> None:
    _, script = make_backfilled_idea(db)
    script_ops.save_edit(db, script, {"conceptTitle": "T", "lines": [{"say": "Edited on the site."}], "hooks": {}})

    concept = wall_concept(db, "chow")

    assert [ln["say"] for ln in concept["script"]] == ["Edited on the site."]


# ── coverage ──

def test_should_list_a_wall_video_that_has_no_piece(db: WMVDB, libdir: Path) -> None:
    (libdir / "WMV_SearchTypo_reel.mp4").write_bytes(b"x")

    found = coverage.check(db)

    assert ([v["file"] for v in found["videos_without_piece"]], found["counts"]["videos_without_piece"]) == (
        ["WMV_SearchTypo_reel.mp4"], 1)


def test_should_not_list_a_wall_video_once_it_has_a_piece(db: WMVDB, libdir: Path) -> None:
    (libdir / "WMV_SearchTypo_reel.mp4").write_bytes(b"x")
    idea = ideas_store.create_idea(db, "Typo", content_type="reel")
    ideas_store.add_output(db, idea, "video", "WMV_SearchTypo_reel.mp4")

    assert coverage.check(db)["videos_without_piece"] == []


def test_should_list_a_piece_whose_file_is_missing_with_its_code(db: WMVDB) -> None:
    idea = ideas_store.create_idea(db, "Typo", content_type="reel")
    ideas_store.add_output(db, idea, "video", "gone.mp4")

    found = coverage.check(db)["pieces_missing_file"]

    assert [(m["key"], m["code"].endswith(".1")) for m in found] == [("gone.mp4", True)]


def test_should_list_a_rendered_carousel_city_without_a_piece(db: WMVDB, libdir: Path) -> None:
    folder = libdir / "carousels" / "a01-x" / "dubai"
    (folder / "cream").mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({"id": "a01-x", "city": "dubai", "title": "X", "styles": ["cream"],
                                                  "slides": 1, "hooks": [], "caption": "", "hashtags": []}))
    (folder / "cream" / "01.jpg").write_bytes(b"jpg")
    library.clear_carousel_cache()

    assert coverage.check(db)["carousels_without_piece"] == [{"id": "a01-x", "city": "dubai"}]


def test_should_list_a_made_idea_with_no_script(db: WMVDB) -> None:
    idea = ideas_store.create_idea(db, "Typo", content_type="reel")
    ideas_store.add_output(db, idea, "video", "x.mp4")

    found = coverage.check(db)["made_without_script"]

    assert [(i["id"], i["stage"]) for i in found] == [(idea, "made")]


def test_should_serve_coverage_over_the_api(client, libdir: Path) -> None:
    (libdir / "WMV_SearchTypo_reel.mp4").write_bytes(b"x")

    got = client.get(f"{API}/library/coverage", headers=BEARER).json()

    assert got["counts"] == {"videos_without_piece": 1, "carousels_without_piece": 0, "pieces_missing_file": 0,
                             "made_without_script": 0}


# ── idea_breakdown ──

def make_graph(db: WMVDB) -> None:
    for kind, names in (("pillar", ("Loss Aversion", "Social Proof")), ("emotion", ("Relief", "FOMO")),
                        ("persona", ("Last-to-Know Larry",)), ("angle", ("A10 · The idk cycle",))):
        for name in names:
            db.upsert_node(kind, name, status="active", meta={"code": name.split(" ")[0]} if kind == "angle" else None)


def made_idea(db: WMVDB, **fields) -> int:
    idea = ideas_store.create_idea(db, "Busiest night", content_type="reel", pitch="Sunday beats Friday.", **fields)
    ideas_store.add_output(db, idea, "video", "x.mp4")
    return idea


def run_breakdown(db: WMVDB, idea: int, answer: dict) -> dict:
    return idea_jobs.run_idea_breakdown(db, {"idea_id": idea}, FakeGemini(text_responses=[answer]))


def test_should_fill_only_the_empty_fields(db: WMVDB) -> None:
    make_graph(db)
    idea = made_idea(db, pillar="Social Proof")

    result = run_breakdown(db, idea, {"pillar": "Loss Aversion", "emotion": "Relief", "format": "bar chart",
                                      "storyline": "myth-bust", "persona": "Last-to-Know Larry", "angle": "A10"})

    got = ideas_store.to_public(db.get_node(idea))
    assert (got["pillar"], got["emotion"], got["format"], got["storyline"], got["persona"], got["angle"],
            sorted(result["filled"])) == ("Social Proof", "Relief", "bar chart", "myth-bust", "Last-to-Know Larry",
                                          "A10 · The idk cycle", ["angle", "emotion", "format", "persona", "storyline"])


def test_should_use_existing_node_names_so_edges_are_created(db: WMVDB) -> None:
    make_graph(db)
    idea = made_idea(db)

    run_breakdown(db, idea, {"pillar": "loss aversion", "emotion": "RELIEF", "format": "f", "storyline": "s",
                             "persona": "Last-to-Know Larry", "angle": "A10"})

    edges = {(e["edge"], e["title"]) for e in ideas_store.get_idea(db, idea)["links"]}
    assert edges >= {("uses_psychology", "Loss Aversion"), ("evokes_emotion", "Relief"),
                     ("targets_persona", "Last-to-Know Larry"), ("derived_from", "A10 · The idk cycle")}


def test_should_skip_a_name_that_is_not_in_the_mind_map(db: WMVDB) -> None:
    make_graph(db)
    idea = made_idea(db)

    result = run_breakdown(db, idea, {"pillar": "Invented Pillar", "emotion": "Relief", "format": "f", "storyline": "s",
                                      "persona": "Nobody", "angle": "A99"})

    got = ideas_store.to_public(db.get_node(idea))
    assert (got["pillar"], got["persona"], got["angle"], got["emotion"], sorted(result["skipped"])) == (
        "", "", "", "Relief", ["angle", "persona", "pillar"])


def test_should_keep_a_phrase_under_sixty_characters(db: WMVDB) -> None:
    make_graph(db)
    idea = made_idea(db)

    run_breakdown(db, idea, {"format": "a long winded description of the format that keeps going on and on",
                             "storyline": "short"})

    got = ideas_store.to_public(db.get_node(idea))
    assert (len(got["format"]) < 60, got["storyline"]) == (True, "short")


def test_should_not_call_the_model_when_nothing_is_empty(db: WMVDB) -> None:
    make_graph(db)
    idea = made_idea(db, pillar="Social Proof", emotion="Relief", format="f", storyline="s", persona="p", angle="a")
    fake = FakeGemini(text_responses=[])

    result = idea_jobs.run_idea_breakdown(db, {"idea_id": idea}, fake)

    assert (result["filled"], fake.prompts) == ({}, [])


def test_should_ask_only_for_the_empty_fields_and_include_the_script(db: WMVDB) -> None:
    make_graph(db)
    idea = made_idea(db, pillar="Social Proof")
    script = store.create_script(db, "idea", idea_id=idea, kind="reel")
    store.add_script_version(db, script, {"lines": [{"say": "Sunday wins.", "on_screen": "SUNDAY"}]}, {}, None)
    fake = FakeGemini(text_responses=[{"emotion": "Relief"}])

    idea_jobs.run_idea_breakdown(db, {"idea_id": idea}, fake)

    prompt = fake.prompts[0]
    assert ("Sunday wins. [on screen: SUNDAY]" in prompt, "pillar: exactly one of" in prompt, "emotion: exactly one of" in prompt) == (
        True, False, True)


def test_should_queue_one_breakdown_job_over_the_api(client) -> None:
    database = api_db()
    make_graph(database)
    idea = made_idea(database)
    database.close()

    res = client.post(f"{API}/ideas/{idea}/breakdown", headers=BEARER)

    assert (res.status_code, res.json()["job_id"] > 0, "pillar" in res.json()["empty"]) == (202, True, True)


def test_should_answer_200_without_a_job_when_nothing_is_empty(client) -> None:
    database = api_db()
    idea = made_idea(database, pillar="a", emotion="b", format="c", storyline="d", persona="e", angle="f")
    database.close()

    res = client.post(f"{API}/ideas/{idea}/breakdown", headers=BEARER)

    assert (res.status_code, res.json()) == (200, {"job_id": None, "empty": []})


def test_should_queue_a_job_for_every_made_idea_with_empty_fields(client) -> None:
    database = api_db()
    made_empty = made_idea(database)
    ideas_store.create_idea(database, "Not made yet", content_type="reel")
    full = ideas_store.create_idea(database, "Full", content_type="reel", pillar="a", emotion="b", format="c",
                                   storyline="d", persona="e", angle="f")
    ideas_store.add_output(database, full, "video", "full.mp4")
    database.close()

    res = client.post(f"{API}/ideas/breakdown-missing", headers=BEARER).json()

    assert ([i["id"] for i in res["ideas"]], len(res["job_ids"]), res["capped"]) == ([made_empty], 1, False)


def test_should_run_the_breakdown_job_with_the_mock_provider(client) -> None:
    database = api_db()
    database.upsert_node("pillar", "Paradox of Choice", status="active")
    database.upsert_node("emotion", "Relief", status="active")
    idea = made_idea(database)
    database.close()
    client.post(f"{API}/ideas/{idea}/breakdown", headers=BEARER)

    database = api_db()
    done = jobs.drain(database)
    filled = ideas_store.to_public(database.get_node(idea))
    database.close()

    assert ([j["status"] for j in done], filled["pillar"], filled["emotion"], filled["storyline"]) == (
        ["done"], "Paradox of Choice", "Relief", "myth-bust")


# ── the backfill script on the real catalogue and the shipped files ──

def _load_backfill():
    import importlib.util
    import sys

    path = Path(__file__).resolve().parents[2] / "scripts/backfill_ideas.py"
    spec = importlib.util.spec_from_file_location("backfill_ideas_recovered", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def real_backfill(tmp_path: Path, libdir: Path):
    module = _load_backfill()
    opts = module.Options(db_path=tmp_path / "real.sqlite", library_dir=libdir, specs_dirs=[libdir / "carousel-specs"])
    yield module, opts


def test_should_import_every_catalogue_concept_and_be_a_no_op_on_the_second_run(real_backfill) -> None:
    module, opts = real_backfill

    first = module.execute(opts, dry_run=False)
    second = module.execute(opts, dry_run=False)

    assert (sum(line.split(": ")[1].startswith("imported") for line in first["recovered"]), first["after"]["coverage"]["videos_without_piece"],
            (second["created_total"], second["updated_total"]),
            {line.split(":")[0]: line.split(": ")[1].split(" ")[0].rstrip(";") for line in second["recovered"]}["chow"]) == (
        18, 0, (0, 0), "unchanged")


def test_should_not_write_anything_on_a_dry_run_of_the_import(real_backfill) -> None:
    module, opts = real_backfill

    result = module.execute(opts, dry_run=True)

    assert (len(result["recovered"]), opts.db_path.exists()) == (19, False)
