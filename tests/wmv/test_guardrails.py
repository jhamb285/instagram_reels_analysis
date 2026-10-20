"""Guardrails: the Kashify ports and every WMV brand rule."""
from __future__ import annotations

import pytest

from reels_kg.wmv import guardrails as g

from .content_helpers import clean_script, script_with

TOKENS = ["city", "city_venues_scanned", "city_weekend_events", "weekend_dates"]


def rules(content: dict) -> list[str]:
    return [v["rule"] for v in g.check_wmv_rules(content, TOKENS)["violations"]]


def with_line(index: int, say: str) -> dict:
    data = clean_script()
    data["lines"][index]["say"] = say
    return data


# ── the clean fixture ──

def test_clean_fixture_passes_all_wmv_rules():
    assert g.check_wmv_rules(clean_script(), TOKENS) == {"passed": True, "violations": []}


def test_clean_fixture_passes_full_guardrails_against_unrelated_source():
    outcome = g.run_script_guardrails(clean_script(), ["Guess how many pasta shapes the average kitchen owns."],
                                      "pastaqueen", "Pasta Queen", allowed_tokens=TOKENS)
    assert outcome.passed and outcome.feedback is None


# ── seeded violations from the plan ──

def test_seeded_download_is_flagged():
    assert "download" in rules(with_line(4, "Download Where's My Vibe and it puts it on one map."))


def test_typed_329_is_flagged():
    assert "typed_number" in rules(with_line(1, "In 329 venues' Instagram stories. Gone by morning."))


def test_typed_number_inside_token_is_not_flagged():
    assert "typed_number" not in rules(clean_script())


def test_single_digit_is_allowed():
    assert "typed_number" not in rules(with_line(2, "You follow 3 of them. Maybe."))


def test_formatted_number_is_flagged():
    assert "typed_number" in rules(with_line(2, "You follow 1,200 of them."))


def test_exhibit_is_flagged():
    assert "exhibit" in rules(with_line(0, "Exhibit A: where do tonight's plans live?"))


def test_platinumlist_mention_is_flagged():
    data = with_line(3, "The rest hide on Platinumlist and social sites you never open.")
    assert "brand_name" in rules(data)


def test_nine_lines_is_flagged():
    data = clean_script()
    data["lines"] = data["lines"][:5] + [{"say": "More.", "on_screen": "", "visual": ""}] * 3 + data["lines"][-1:]
    assert len(data["lines"]) == 9 and "line_count" in rules(data)


def test_four_lines_is_flagged():
    data = clean_script()
    data["lines"] = data["lines"][:3] + data["lines"][-1:]
    assert "line_count" in rules(data)


def test_wrong_end_card_line_is_flagged():
    data = clean_script()
    data["end_card"]["line"] = "Tonight is yours."
    assert "end_card" in rules(data)


def test_end_card_wrong_url_is_flagged():
    data = clean_script()
    data["end_card"]["url"] = "wmv.app"
    assert "end_card" in rules(data)


def test_last_line_must_end_with_tonight_is_allowed():
    assert "end_card" in rules(with_line(5, "Tonight is allowed. You just pick."))


def test_missing_payoff_is_flagged():
    data = clean_script()
    data["end_card"]["payoff"] = ""
    assert "end_card" in rules(data)


# ── other brand rules ──

@pytest.mark.parametrize("text", ["AI finds your night.", "Our A.I reads stories.", "ai-powered plans"])
def test_ai_whole_word_is_flagged(text):
    assert "ai" in rules(with_line(0, text))


def test_dubai_and_said_are_not_ai():
    assert "ai" not in rules(with_line(0, "Dubai said nothing's on. It is."))


@pytest.mark.parametrize("name", ["BookMyShow", "Google Maps", "TikTok", "WhatsApp", "Eventbrite", "x.com"])
def test_other_brand_names_are_flagged(name):
    assert "brand_name" in rules(with_line(3, f"The rest hide on {name} all night."))


def test_instagram_is_allowed():
    assert "brand_name" not in rules(with_line(3, "The rest hide on Instagram all night."))


def test_case_sensitive_brand_words_do_not_flag_everyday_words():
    assert "brand_name" not in rules(with_line(3, "Every district has a fever for threads of insider tips."))


def test_brand_in_hashtag_is_flagged():
    data = clean_script()
    data["hashtags"].append("TikTokMadeMeDoIt")
    assert "brand_name" not in rules(data)  # hashtags are one word; whole-word match only
    data["hashtags"].append("TikTok")
    assert "brand_name" in rules(data)


def test_emoji_is_flagged():
    assert "emoji" in rules(with_line(0, "Where do plans live? 🎉"))


def test_unknown_token_is_flagged():
    assert "unknown_token" in rules(with_line(1, "In {{city_bars}} venues' stories."))


def test_word_count_at_or_over_100_is_flagged():
    data = clean_script()
    data["lines"][2]["say"] = " ".join(["word"] * 60)
    assert "word_count" in rules(data)


def test_spoken_words_counts_token_as_one_word():
    assert g.spoken_words("In {{city_venues_scanned}} venues. Gone.") == 4


def test_missing_hooks_are_flagged():
    data = clean_script()
    data["hooks"].pop("c")
    assert "hooks" in rules(data)


def test_violation_records_location():
    v = g.check_wmv_rules(with_line(2, "Download it."), TOKENS)["violations"][0]
    assert v == {"rule": "download", "detail": "Download", "where": "lines[2].say"}


def test_feedback_mentions_each_failed_rule():
    data = with_line(1, "In 329 venues. Download it. Exhibit B.")
    outcome = g.run_script_guardrails(data, [], allowed_tokens=TOKENS)
    assert not outcome.passed
    assert all(s in outcome.feedback for s in ('"329"', "download", "exhibit"))


def test_report_shape_is_stable():
    report = g.run_script_guardrails(clean_script(), [], allowed_tokens=TOKENS, attempt=2).report
    assert set(report) == {"similarity", "impersonation", "claims", "wmv", "passed", "attempt"}
    assert report["similarity"]["attempts"] == 2


# ── Kashify ports ──

SOURCE = ("Guess how many pasta shapes the average kitchen owns. Twenty three. And you only cook with one of them. "
          "The other shapes sit in the back of the cupboard waiting for a dinner party that never happens.")


def test_similarity_flags_copied_wording():
    report = g.check_similarity([SOURCE], [SOURCE], 0.35, 8)
    assert not report["passed"] and report["containment"] == 1.0 and report["offendingPhrases"]


def test_similarity_passes_fresh_wording():
    report = g.check_similarity(["Where do tonight's plans live? On a map."], [SOURCE], 0.35, 8)
    assert report["passed"] and report["containment"] == 0.0


def test_similarity_passes_without_source():
    assert g.check_similarity(["anything at all here"], [], 0.35, 8)["passed"]


def test_similarity_longest_run_triggers_failure():
    copied = "waiting for a dinner party that never happens again"
    report = g.check_similarity([copied + " " + "fresh words " * 30], [SOURCE], 0.99, 8)
    assert not report["passed"] and report["longestRun"] >= 8


def test_longest_common_word_run():
    assert g.longest_common_word_run("a b c d".split(), "x b c d y".split()) == (3, "b c d")


def test_word_shingles_skip_all_stopword_grams():
    assert g.word_shingles("the a an and venue".split(), 4) == ["a an and venue"]


def test_containment_of_empty_candidate_is_zero():
    assert g.containment([], {"x"}) == 0.0


def test_banned_phrases_include_source_hook_first():
    phrases = g.banned_phrases_from_source("Guess how many pasta shapes?", SOURCE, None)
    assert phrases[0] == "Guess how many pasta shapes?" and len(phrases) <= 13


def test_impersonation_flags_handle_and_name():
    report = g.check_impersonation("Like @pastaqueen and Maria Rossi say", "pastaqueen", "Maria Rossi")
    assert not report["passed"] and "@pastaqueen" in report["hits"] and "Maria Rossi" in report["hits"]


def test_impersonation_flags_identity_claim():
    assert not g.check_impersonation("Hi, I'm rossi and", "someone", "Maria Rossi")["passed"]


def test_impersonation_ignores_short_handles():
    assert g.check_impersonation("we go out", "we", None)["passed"]


@pytest.mark.parametrize("text,category", [
    ("We guarantee a great night.", "guaranteed_results"),
    ("Earn $500 a week", "income"),
    ("cures anxiety fast", "medical"),
    ("my clients made 10 friends", "testimonial"),
])
def test_claims_blocked(text, category):
    report = g.check_claims(text)
    assert not report["passed"] and report["blocked"][0]["category"] == category


def test_before_after_is_only_a_warning():
    report = g.check_claims("before and after your Friday")
    assert report["passed"] and report["warnings"][0]["category"] == "before_after"


def test_banned_words_block():
    assert not g.check_claims("totally lit night", set(), ["lit"])["passed"]


def test_guardrail_feedback_for_similarity_impersonation_and_claims():
    data = script_with(caption=SOURCE + " @pastaqueen guarantee")
    outcome = g.run_script_guardrails(data, [SOURCE], "pastaqueen", None, allowed_tokens=TOKENS)
    assert "Too close to the source" in outcome.feedback and "source creator" in outcome.feedback
    assert "disallowed claims" in outcome.feedback


def test_feature_claims_are_flagged():
    from reels_kg.wmv.guardrails import WORD_RULES

    pattern = dict((rule, rx) for rule, rx, _ in WORD_RULES)["feature_claim"]
    for text in ("Free, ticketed, community.", "join the WMV community", "see the real-time crowd vibe", "Book your table now", "buy tickets here"):
        assert pattern.search(text), text
    for text in ("Your maps app shows places.", "free gigs, community events, all on one map", "every venue's stories", "ticket platforms"):
        assert not pattern.search(text), text
