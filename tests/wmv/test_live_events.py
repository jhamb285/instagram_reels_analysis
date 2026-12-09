"""The coming weekend's real events as prompt text, and the carousel rules a format-faithful script relies on."""
from __future__ import annotations

from datetime import date

import pytest

from reels_kg.wmv import carousel_spec, live_events


def make_event(name: str, day: str, venue: str = "Indiranagar SOCIAL", **extra) -> dict:
    return {"event_name": name, "event_date": day, "venue_name": venue, "event_time": "9:00 PM onwards", "artist": None,
            "confidence_score": "95", "event_categories": [{"primary": "Club Night", "secondary": "DJ Set"}], **extra}


def fake_fetch(events: list[dict]):
    def fetch(url: str) -> dict:
        if "/api/venues" in url:
            return {"data": [{"name": "Indiranagar SOCIAL", "area": "HAL 2nd Stage, Indiranagar"}]}
        return {"data": events}
    return fetch


def test_weekend_days_are_the_coming_friday_to_sunday():
    sunday, friday = date(2026, 11, 29), date(2026, 12, 4)
    assert [d.isoformat() for d in live_events.weekend_days(sunday)] == ["2026-12-04", "2026-12-05", "2026-12-06"]
    assert live_events.weekend_days(friday)[0] == friday


def test_block_lists_real_events_by_day_with_area_time_and_vibe():
    events = [make_event("Disco Dollz", "2026-12-05"), make_event("Midweek Thing", "2026-12-02")]
    block = live_events.events_block("bangalore", date(2026, 11, 29), fake_fetch(events))
    assert "### Saturday 5 Dec" in block
    assert "Disco Dollz | - | Indiranagar SOCIAL | Indiranagar | 9 pm | Club Night / DJ Set" in block
    assert "Midweek Thing" not in block


def test_duplicates_business_events_and_rule_breaking_names_are_left_out():
    events = [make_event("Sufi Night ft. Someone", "2026-12-05"), make_event("Sufi Night ft. Someone at SkyDeck", "2026-12-05"),
              make_event("Tech Summit", "2026-12-05", event_categories=[{"primary": "Business Event", "secondary": "Talk"}]),
              make_event("Section 140 Vol", "2026-12-05")]
    rows = live_events.weekend_events("bangalore", date(2026, 11, 29), fake_fetch(events))["Saturday 5 Dec"]
    assert [r["name"] for r in rows] == ["Sufi Night ft. Someone"]


def test_a_site_failure_gives_an_empty_block():
    def boom(_url: str) -> dict:
        raise OSError("down")
    assert live_events.events_block("dubai", date(2026, 11, 29), boom) == ""


def test_calendar_dates_are_not_typed_numbers():
    assert carousel_spec._copy_problems("Saturday, 12 Dec at 9:30 pm") == []  # noqa: SLF001
    assert carousel_spec._copy_problems("47 stories deep") != []  # noqa: SLF001


def test_names_the_kit_lint_rejects_are_left_out():
    from reels_kg.wmv import live_events

    assert live_events._usable("Sufi Night", "SkyDeck")
    assert not live_events._usable("The Eras Night 3.0", "Yeda Republic")
    assert not live_events._usable("F1 Finale Live: Abu Dhabi GP", "SkyDeck")


def test_should_turn_reel_tokens_and_clipless_still_covers_into_what_the_kit_accepts() -> None:
    from types import SimpleNamespace

    from reels_kg.wmv import carousel_writer

    inp = SimpleNamespace(studio_id="i13-x", series="I", city="dubai", match_ref="", carried_by="", pictures=[])
    raw = {"slides": [{"layout": "cover", "visual": {"kind": "still"}},
                      {"layout": "compare", "right": {"value": "{{city_venues_scanned}}", "note": "Venues scanned in {{city}}"}},
                      {"layout": "stat", "value": "{{city_weekend_events}}"}]}

    spec = carousel_writer.normalise(raw, inp)

    assert spec["slides"][0]["visual"]["kind"] == "type"
    assert spec["slides"][1]["right"] == {"value": "{{dubai.venues_scanned}}", "note": "Venues scanned in Dubai"}
    assert spec["slides"][2]["value"] == "{{dubai.weekend}}"
    assert spec["facts_used"] == ["dubai.venues_scanned", "dubai.weekend"]


def test_should_keep_a_still_cover_that_has_its_clip() -> None:
    from types import SimpleNamespace

    from reels_kg.wmv import carousel_writer

    raw = {"slides": [{"layout": "cover", "visual": {"kind": "still", "clip": "326459_1", "handle": "@venue"}}]}

    spec = carousel_writer.normalise(raw, SimpleNamespace(studio_id="i1-x", series="I", city="dubai", match_ref="", carried_by="", pictures=[]))

    assert spec["slides"][0]["visual"]["kind"] == "still"


@pytest.mark.parametrize("value, fits", [("Quiet sand", True), ("Before water", True), ("Busy evenings", False),
                                         ("{{dubai.venues_scanned}}", True)])
def test_should_limit_how_long_a_comparison_value_can_be(value: str, fits: bool) -> None:
    from reels_kg.wmv import carousel_spec

    check = carousel_spec._Check()
    slide = {"left": {"label": "Then", "value": value, "note": "A note"}, "right": {"label": "Now", "note": "A note"}}

    carousel_spec._rule_compare(check, "$.slides[2]", slide)

    assert (not [e for e in check.problems if ".left.value" in e]) is fits
