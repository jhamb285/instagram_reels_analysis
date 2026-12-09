"""Script version diffs, the build path rule and the line mapping (build_diff)."""
from __future__ import annotations

import copy

from reels_kg.wmv import build_diff as bd


def line(n: int, say: str = "", script_line: int | None = ..., voiced: bool | None = None, **more) -> dict:
    extra = {"n": n} | ({} if script_line is ... else {"script_line": script_line})
    out = {"say": say, "on_screen": more.pop("on_screen", ""), "visual": more.pop("visual", ""),
           "voiced": bool(say) if voiced is None else voiced, "at": float(n), "dur": 1.0, "extra": extra}
    return out | more


def draft(**over) -> dict:
    base = {"hooks": {"a": {"say": "Hook A", "on_screen": "A"}, "b": {"say": "Hook B", "on_screen": "B"}},
            "lines": [line(1, "One.", 1), line(2, "", None, on_screen="SWIPE"), line(3, "Three.", 2)],
            "recovered": {"concept": "zzz", "project_dir": "videos/WMV_X"}}
    return base | over


def edited(base: dict, index: int, **fields) -> dict:
    out = copy.deepcopy(base)
    out["lines"][index].update(fields)
    return out


def test_should_list_a_say_change_with_the_line_number_the_owner_sees():
    result = bd.diff_drafts(draft(), edited(draft(), 2, say="Third."))
    assert result.changes == [{"target": "line 3", "field": "say", "before": "Three.", "after": "Third."}]


def test_should_report_a_voiced_switch_as_a_boolean_change():
    result = bd.diff_drafts(draft(), edited(draft(), 1, voiced=True))
    assert result.changes == [{"target": "line 2", "field": "voiced", "before": False, "after": True}]


def test_should_report_hook_changes_by_upper_case_letter():
    new = draft()
    new["hooks"]["b"]["say"] = "Another"
    assert bd.diff_drafts(draft(), new).changes[0]["target"] == "hook B"


def test_should_find_an_added_line_by_recovered_number():
    new = draft()
    new["lines"].append({"say": "New beat", "on_screen": "", "visual": "", "voiced": True})
    result = bd.diff_drafts(draft(), new)
    assert result.added == [4] and result.structural


def test_should_find_a_removed_line():
    new = draft()
    del new["lines"][1]
    assert bd.diff_drafts(draft(), new).removed == [2]


def test_should_find_moved_lines():
    new = draft()
    new["lines"][0], new["lines"][2] = new["lines"][2], new["lines"][0]
    assert bd.diff_drafts(draft(), new).reordered


def test_should_compare_by_position_when_lines_have_no_numbers():
    plain = {"lines": [{"say": "a"}, {"say": "b"}]}
    result = bd.diff_drafts(plain, {"lines": [{"say": "a"}, {"say": "b"}, {"say": "c"}]})
    assert result.added == [3]


def test_should_choose_voice_when_only_spoken_words_changed():
    diff = bd.diff_drafts(draft(), edited(draft(), 0, say="Uno."))
    assert bd.choose_path(edited(draft(), 0, say="Uno."), "x", diff)[0] == "voice"


def test_should_choose_voice_for_a_voiced_switch():
    new = edited(draft(), 2, voiced=False)
    assert bd.choose_path(new, "x", bd.diff_drafts(draft(), new))[0] == "voice"


def test_should_choose_ai_when_on_screen_text_changed():
    new = edited(draft(), 0, on_screen="BIG")
    assert bd.choose_path(new, "x", bd.diff_drafts(draft(), new))[0] == "ai"


def test_should_choose_ai_when_a_line_was_added():
    new = draft()
    new["lines"].append({"say": "x", "voiced": True})
    assert bd.choose_path(new, "x", bd.diff_drafts(draft(), new))[0] == "ai"


def test_should_choose_ai_without_a_build_key():
    new = edited(draft(), 0, say="Uno.")
    assert bd.choose_path(new, None, bd.diff_drafts(draft(), new))[0] == "ai"


def test_should_choose_ai_without_a_usable_project_folder():
    new = edited(draft(), 0, say="Uno.")
    new["recovered"]["project_dir"] = "videos/WMV_Vox (cuts A/, B/)"
    assert bd.choose_path(new, "x", bd.diff_drafts(draft(), new))[0] == "ai"


def test_should_choose_ai_when_the_line_is_not_in_the_voice_script():
    new = edited(draft(), 1, voiced=True, say="Swipe")  # line 2 has script_line None
    path, reason = bd.choose_path(new, "x", bd.diff_drafts(draft(), new))
    assert path == "ai" and "not in the voice script" in reason


def test_should_choose_ai_when_the_line_mapping_is_unknown():
    old = draft()
    for ln in old["lines"]:
        ln["extra"].pop("script_line", None)
    new = edited(old, 0, say="Uno.")
    assert bd.script_line_map(new) is None and bd.choose_path(new, "x", bd.diff_drafts(old, new))[0] == "ai"


def test_should_map_lines_from_the_recovered_file_when_the_draft_lost_them():
    old = {"lines": [{"say": "x", "voiced": True} for _ in range(9)], "recovered": {"concept": "c01"}}
    assert bd.script_line_map(old) == [1, 2, 3, 4, 5, 6, None, None, 7]


def test_should_not_map_from_the_recovered_file_when_the_count_differs():
    old = {"lines": [{"say": "x"}] * 4, "recovered": {"concept": "c01"}}
    assert bd.script_line_map(old) is None


def test_should_not_map_a_recovered_file_that_does_not_state_script_lines():
    old = {"lines": [{"say": "x"}] * 8, "recovered": {"concept": "cguess"}}
    assert bd.script_line_map(old) is None


def test_should_send_the_worker_numbered_lines_with_script_line_and_caption():
    sent = bd.worker_draft(draft(lines=[line(1, "One.", 1, caption="One {{x}}."), line(2, "", None)]))
    assert (sent["lines"][0]["n"], sent["lines"][0]["script_line"], sent["lines"][0]["caption"]) == (1, 1, "One {{x}}.")
    assert sent["lines"][1]["script_line"] is None and "caption" not in sent["lines"][1]
    assert set(sent["hooks"]) == {"A", "B"}


def test_should_only_keep_the_pieces_own_hook_for_a_hook_cut():
    new = draft()
    new["hooks"]["a"]["say"], new["hooks"]["b"]["say"] = "X", "Y"
    scoped = bd.scope_to_piece(bd.diff_drafts(draft(), new), "hook", "B")
    assert [c["target"] for c in scoped.changes] == ["hook B"]


def test_should_drop_hook_changes_for_a_full_cut():
    new = draft()
    new["hooks"]["a"]["say"] = "X"
    assert bd.scope_to_piece(bd.diff_drafts(draft(), new), "full", "").empty


def test_should_describe_changes_in_plain_sentences():
    assert bd.describe_change({"target": "line 2", "field": "voiced", "before": False, "after": True}) == "Line 2: now voiced"
    assert bd.describe_change({"target": "line 5", "field": "on_screen", "before": "A", "after": "B"}) == "Line 5 on screen: “A” → “B”"
