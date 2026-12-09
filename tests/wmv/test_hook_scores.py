"""hook_scores: the lookup key, storing and reading entries, importing the embedded blob, missing scorer."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from reels_kg.wmv import hook_scores
from reels_kg.wmv.db import WMVDB

ENTRY = {"score": 81.4, "verdict": "STRONG", "weakest": "FRONTLOAD",
         "checks": {"LENGTH": {"score": 100.0, "detail": "10 words"}}, "flags": ["x"], "fix": "add a number",
         "options": [{"hook": "Better line", "score": 90, "why": "number first"}]}


def _page(tmp_path: Path, data: dict) -> Path:
    page = tmp_path / "library.html"
    blob = json.dumps(data).replace("</", "<\\/")
    page.write_text(f'<!-- HOOK-SCORES:START --><script type="application/json" id="hook-scores">{blob}</script>'
                    "<!-- HOOK-SCORES:END -->", encoding="utf-8")
    return page


@pytest.mark.parametrize("line, expected", [
    ("  “It’s late.”  ", "it's late."),
    ('"Quoted"', "quoted"),
    ("Mixed CASE", "mixed case"),
    ("", ""),
])
def test_should_normalise_a_line_like_the_page_does(line: str, expected: str) -> None:
    assert hook_scores.norm(line) == expected


def test_should_store_and_read_back_an_entry_in_the_page_shape(db: WMVDB) -> None:
    hook_scores.put(db, "Where did the plan go?", ENTRY)

    assert hook_scores.get(db, "where did the plan go?") == {k: ENTRY[k] for k in ENTRY}


def test_should_return_none_for_a_line_without_a_score(db: WMVDB) -> None:
    assert hook_scores.get(db, "unknown line") is None


def test_should_replace_a_score_on_a_second_put(db: WMVDB) -> None:
    hook_scores.put(db, "A line", ENTRY)

    hook_scores.put(db, "A line", {**ENTRY, "score": 12.0})

    assert (hook_scores.get(db, "A line")["score"], hook_scores.count(db)) == (12.0, 1)


def test_should_import_the_blob_and_be_idempotent(db: WMVDB, tmp_path: Path) -> None:
    page = _page(tmp_path, {"line one": ENTRY, "line two": {**ENTRY, "score": 40.0, "carousel": True}})

    first = hook_scores.import_blob(db, page)
    second = hook_scores.import_blob(db, page)

    assert (first, second, hook_scores.get(db, "line two")["carousel"]) == (
        {"imported": 2, "updated": 0, "unchanged": 0}, {"imported": 0, "updated": 0, "unchanged": 2}, True)


def test_should_update_a_changed_entry_on_reimport(db: WMVDB, tmp_path: Path) -> None:
    hook_scores.import_blob(db, _page(tmp_path, {"line one": ENTRY}))

    counts = hook_scores.import_blob(db, _page(tmp_path, {"line one": {**ENTRY, "score": 50.0}}))

    assert (counts["updated"], hook_scores.get(db, "line one")["score"]) == (1, 50.0)


def test_should_import_nothing_when_the_page_has_no_blob(db: WMVDB, tmp_path: Path) -> None:
    page = tmp_path / "plain.html"
    page.write_text("<html></html>", encoding="utf-8")

    assert hook_scores.import_blob(db, page) == {"imported": 0, "updated": 0, "unchanged": 0}


def test_should_read_the_blob_of_the_real_library_page(db: WMVDB) -> None:
    real = Path(hook_scores.__file__).parent / "static/library.html"

    counts = hook_scores.import_blob(db, real)

    assert counts["imported"] > 0


def test_should_score_any_non_empty_line_with_the_built_in_scorer(db: WMVDB) -> None:
    result = hook_scores.ensure(db, "Friday has 3x the events of Monday")

    assert (result["scorer"], hook_scores.get(db, "friday has 3x the events of monday")["score"]) == (
        "wmv-1", result["score"])


def test_should_return_none_and_store_nothing_for_a_blank_line(db: WMVDB) -> None:
    assert (hook_scores.score_line("   "), hook_scores.ensure(db, " "), hook_scores.count(db)) == (None, None, 0)


def test_should_not_touch_an_existing_row_when_ensuring(db: WMVDB) -> None:
    hook_scores.put(db, "Old line", ENTRY)

    hook_scores.ensure(db, "Old line")

    assert hook_scores.get(db, "Old line") == {k: ENTRY[k] for k in ENTRY}


def test_should_not_read_the_third_party_scorer_any_more() -> None:
    assert not hasattr(hook_scores, "SCORER_DIR_ENV")


def test_should_fill_only_missing_rows_in_rescore_missing(db: WMVDB) -> None:
    from reels_kg.wmv import ideas_store, store

    hook_scores.put(db, "Already scored", ENTRY)
    ideas_store.create_idea(db, "An idea", hooks=["Already scored", "Brand new hook about 3 Fridays"])
    sid = store.create_script(db, "idea", kind="carousel", label="t")
    store.add_script_version(db, sid, {"hooks": [{"id": "a", "cover": "Your last five fridays"}]}, {}, None)

    added = hook_scores.rescore_missing(db)

    assert (added, hook_scores.get(db, "Already scored")["score"], hook_scores.get(db, "Your last five fridays")["scorer"],
            hook_scores.rescore_missing(db)) == (2, 81.4, "wmv-1", 0)
