"""The built-in hook scorer: shape, determinism, direction of each check, and calibration against the 56 old scores."""
from __future__ import annotations

from pathlib import Path

import pytest

from reels_kg.wmv import hook_scorer, hook_scores

LIBRARY = Path(hook_scorer.__file__).parent / "static/library.html"
CHECKS = ("LENGTH", "SPECIFICITY", "STAKES", "FRONTLOAD", "ADDRESS")
MIN_SPEARMAN = 0.6
MIN_VERDICT_AGREEMENT = 0.7


def _check(line: str, name: str) -> float:
    return hook_scorer.score_hook(line)["checks"][name]["score"]


def _ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def spearman(a: list[float], b: list[float]) -> float:
    ra, rb = _ranks(a), _ranks(b)
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    cov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    return cov / (sum((x - ma) ** 2 for x in ra) * sum((y - mb) ** 2 for y in rb)) ** 0.5


def test_should_return_the_page_shape() -> None:
    result = hook_scorer.score_hook("Friday has 3x the events of Monday")

    assert (sorted(result), list(result["checks"]), sorted(result["checks"]["LENGTH"])) == (
        sorted(["score", "verdict", "weakest", "checks", "flags", "fix", "options", "scorer"]), list(CHECKS),
        ["detail", "score"])


def test_should_keep_every_score_in_range_and_name_the_weakest_check() -> None:
    result = hook_scorer.score_hook("Things to do this weekend")

    assert (0 <= result["score"] <= 100, result["weakest"] in CHECKS, result["options"], result["scorer"]) == (
        True, True, [], "wmv-1")


def test_should_be_deterministic() -> None:
    assert hook_scorer.score_hook("Where's everyone going tonight?") == hook_scorer.score_hook("Where's everyone going tonight?")


@pytest.mark.parametrize("line", ["", "   ", "\n", "...", None])
def test_should_return_none_for_an_empty_line(line: str | None) -> None:
    assert hook_scorer.score_hook(line or "") is None


@pytest.mark.parametrize("worse, better, check", [
    ("Things to do this weekend", "Friday has 3x the events of Monday", "SPECIFICITY"),
    ("Dubai nights", "Dubai has 300 venues on Friday", "LENGTH"),
    ("Dubai has 300 venues on Friday and you follow six of them and still stay in because nobody sends you the plan",
     "Dubai has 300 venues on Friday", "LENGTH"),
    ("Tonight's plan is in a story", "Nobody told you tonight's plan was in a story", "STAKES"),
    ("Have you ever wondered about Friday plans in Dubai", "Friday plans in Dubai? Nobody sent you one", "FRONTLOAD"),
    ("Tonight's plan is in a story", "Your plan is in a story", "ADDRESS"),
    ("We built an app for events", "You still have no plan for Friday", "ADDRESS"),
])
def test_should_move_each_check_in_the_right_direction(worse: str, better: str, check: str) -> None:
    assert _check(worse, check) < _check(better, check)


def test_should_score_the_concrete_line_above_the_vague_one() -> None:
    assert (hook_scorer.score_hook("Friday has 3x the events of Monday")["score"]
            > hook_scorer.score_hook("Things to do this weekend")["score"])


def test_should_flag_a_brand_first_opener_as_a_dealbreaker() -> None:
    result = hook_scorer.score_hook("We are WMV and we find your plans")

    assert (any(f.startswith("dealbreaker") for f in result["flags"]), result["verdict"]) == (True, "WEAK")


def test_should_name_the_weakest_check_in_a_plain_fix() -> None:
    result = hook_scorer.score_hook("Tonight's plan is in a story")

    assert (result["weakest"], result["fix"].endswith(".")) == ("SPECIFICITY", True)


def test_should_use_the_verdict_thresholds_of_the_old_scores() -> None:
    assert [hook_scorer._verdict(s) for s in (70.0, 69.9, 50.0, 49.9)] == ["STRONG", "OK", "OK", "WEAK"]  # noqa: SLF001


def test_should_agree_with_the_old_scores_on_the_56_library_hooks() -> None:
    blob = hook_scores.read_blob(LIBRARY)
    old = [e["score"] for e in blob.values()]
    new = [hook_scorer.score_hook(line) for line in blob]

    rho = spearman(old, [r["score"] for r in new])
    same = sum(e["verdict"] == r["verdict"] for e, r in zip(blob.values(), new)) / len(blob)

    assert len(blob) == 56
    assert rho >= MIN_SPEARMAN, f"Spearman {rho:.3f}"
    assert same >= MIN_VERDICT_AGREEMENT, f"verdict agreement {same:.3f}"
