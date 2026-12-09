"""A hand-saved reel script: on-screen-only lines, hookless scripts, voiced/at/dur kept through save and restore."""
from __future__ import annotations

import pytest

from reels_kg.wmv import script_ops, store, writer
from reels_kg.wmv.db import WMVDB

from .content_helpers import cdb, clean_script  # noqa: F401


def _draft(**changes) -> dict:
    base = {"conceptTitle": "Hand edit", "hooks": {},
            "lines": [{"say": "Open the map.", "on_screen": "MAP", "visual": "map"},
                      {"say": "", "on_screen": "Silent title", "visual": "", "voiced": False, "at": 2.8, "dur": 5.8},
                      {"say": "Pick a vibe.", "on_screen": "", "visual": "", "at": 8.6, "dur": 1.5}]}
    return {**base, **changes}


def test_should_keep_a_line_with_only_on_screen_text() -> None:
    out = writer.normalize_manual_script(_draft())

    assert [line["on_screen"] for line in out["lines"]] == ["MAP", "Silent title", ""]


def test_should_still_drop_the_ai_path_line_with_no_say_and_no_visual() -> None:
    data = clean_script()
    data["lines"] = [*data["lines"], {"say": "", "on_screen": "only text", "visual": ""}]

    assert all(line["say"] or line["visual"] for line in writer.normalize_script(data)["lines"])


def test_should_default_voiced_from_say_and_keep_timings() -> None:
    lines = writer.normalize_manual_script(_draft())["lines"]

    assert [line["voiced"] for line in lines] == [True, False, True]
    assert (lines[1]["at"], lines[1]["dur"], lines[0]["at"]) == (2.8, 5.8, None)


def test_should_accept_zero_to_five_hooks_without_padding() -> None:
    assert writer.normalize_manual_script(_draft())["hooks"] == {}
    hooks = {"a": {"say": "One"}, "e": {"say": "Five", "type": "custom", "format": "slab", "voiced": False}}

    out = writer.normalize_manual_script(_draft(hooks=hooks))["hooks"]

    assert sorted(out) == ["a", "e"]
    assert (out["e"]["type"], out["e"]["format"], out["e"]["voiced"]) == ("custom", "slab", False)


def test_should_keep_forty_lines_and_not_append_the_end_card_line() -> None:
    lines = [{"say": f"Line {i}.", "on_screen": "", "visual": ""} for i in range(40)]

    out = writer.normalize_manual_script(_draft(lines=lines))

    assert len(out["lines"]) == 40 and "Tonight is allowed" not in out["lines"][-1]["say"]


def test_should_still_require_three_hooks_for_the_ai_path() -> None:
    data = clean_script()
    data["hooks"] = {}
    with pytest.raises(writer.ScriptParseError):
        writer.normalize_script(data)


def _script_id(db: WMVDB) -> int:
    script_id = store.create_script(db, "brief")
    store.add_script_version(db, script_id, clean_script(), {}, None)
    return script_id


def test_should_save_a_hookless_script_and_keep_voiced_at_dur_through_restore(cdb: WMVDB) -> None:  # noqa: F811
    script_id = _script_id(cdb)

    saved = script_ops.save_edit(cdb, script_id, _draft())
    script_ops.save_edit(cdb, script_id, _draft(conceptTitle="Second"))
    restored = script_ops.restore(cdb, script_id, saved["version"])

    for result in (saved, restored):
        lines = result["draft"]["lines"]
        assert result["draft"]["hooks"] == {}
        assert [(ln["voiced"], ln["at"], ln["dur"]) for ln in lines] == [(True, None, None), (False, 2.8, 5.8), (True, 8.6, 1.5)]


def test_should_copy_the_new_line_fields_into_a_duplicate(cdb: WMVDB) -> None:  # noqa: F811
    script_id = _script_id(cdb)
    script_ops.save_edit(cdb, script_id, _draft())

    copy = script_ops.duplicate(cdb, script_id, "variant")

    lines = store.get_script(cdb, copy["script_id"], with_versions=False)["draft"]["lines"]
    assert lines[1]["voiced"] is False and lines[1]["dur"] == 5.8


def test_should_export_a_hookless_script_without_its_silent_lines(cdb: WMVDB) -> None:  # noqa: F811
    from reels_kg.wmv.export import build_entry

    script_id = _script_id(cdb)
    script_ops.save_edit(cdb, script_id, _draft())

    _key, entry = build_entry(store.get_script(cdb, script_id, with_versions=False))

    assert entry["hooks"] == {} and len(entry["lines"]) == 2
