"""Real WMV events for the coming weekend, as prompt text for a format-faithful carousel (a dated event guide).

Read-only: two GETs on the public site API (the same ones the Mac's render-day harvest uses). Any failure gives an
empty block, and the writer is told to build the guide without naming events.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.parse
import urllib.request
from datetime import date, timedelta
from typing import Any, Callable

from . import brand, carousel_spec

log = logging.getLogger("wmv.live_events")

TIMEOUT_S = 20
PER_DAY = 14
SKIP_PRIMARY = ("business event",)
Fetch = Callable[[str], Any]


def _get(url: str) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": "wmv-content/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:  # noqa: S310 (fixed https site URL)
        return json.loads(response.read().decode("utf-8"))


def weekend_days(today: date) -> list[date]:
    """The coming Friday, Saturday and Sunday. On a Friday that is today; on a Saturday or Sunday, next week's."""
    friday = today + timedelta(days=(4 - today.weekday()) % 7)
    return [friday + timedelta(days=i) for i in range(3)]


def day_label(day: date) -> str:
    return f"{day.strftime('%A')} {day.day} {day.strftime('%b')}"


def _clock(raw: Any) -> str:
    """'9:00 PM onwards' -> '9 pm'; 'Late Night' -> 'Late'; anything else unreadable -> ''."""
    text = str(raw or "").strip()
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap]m)\b", text, re.I)
    if m:
        minutes = f":{m.group(2)}" if m.group(2) and m.group(2) != "00" else ""
        return f"{int(m.group(1))}{minutes} {m.group(3).lower()}"
    return "Late" if re.search(r"\blate\b", text, re.I) else ""


def _vibe(event: dict) -> tuple[str, str]:
    cats = [c for c in event.get("event_categories") or [] if isinstance(c, dict)]
    first = cats[0] if cats else {}
    return str(first.get("primary") or "").strip(), str(first.get("secondary") or "").strip()


# The kit's lint (carousels/lint.mjs) is stricter than the site's check: any two digits ("3.0", "2,000") and these cities.
_KIT_NUMBER_RE = re.compile(r"\d[\d,.:/]*\d")
_OTHER_CITY_RE = re.compile(r"\b(Mumbai|Delhi|New Delhi|Pune|Hyderabad|Chennai|Kolkata|Goa|Abu Dhabi|Sharjah|Doha|Riyadh)\b", re.I)


def _usable(name: str, venue: str) -> bool:
    """Names the carousel rules would reject (typed numbers, other brands, other cities) are left out rather than rewritten."""
    text = f"{name} {venue}"
    return (bool(name and venue) and not _KIT_NUMBER_RE.search(text) and not _OTHER_CITY_RE.search(text)
            and not carousel_spec._copy_problems(text))  # noqa: SLF001


def weekend_events(city: str, today: date | None = None, fetch: Fetch = _get) -> dict[str, list[dict]]:
    """{day label: [{name, who, venue, area, time, primary, secondary}]} for the coming weekend, best first."""
    days = weekend_days(today or date.today())
    base = brand.SITE if str(brand.SITE).startswith("http") else f"https://{brand.SITE}"
    query = urllib.parse.urlencode({"city": city, "limit": 1000})
    events = (fetch(f"{base}/api/events?{query}") or {}).get("data") or []
    try:
        venues = (fetch(f"{base}/api/venues?{query}") or {}).get("data") or []
    except Exception as e:  # noqa: BLE001 (areas are optional)
        log.warning("venue areas unavailable: %s", e)
        venues = []
    areas = {str(v.get("name") or "").strip().lower(): str(v.get("area") or "").split(",")[-1].strip() for v in venues}
    out: dict[str, list[dict]] = {}
    for day in days:
        seen: set[tuple[str, str]] = set()
        rows = []
        for event in sorted((e for e in events if e.get("event_date") == day.isoformat()),
                            key=lambda e: -float(e.get("confidence_score") or 0)):
            name, venue = str(event.get("event_name") or "").strip(), str(event.get("venue_name") or "").strip()
            primary, secondary = _vibe(event)
            key = (re.sub(r"[^a-z0-9]", "", name.lower())[:18], venue.lower())
            if key in seen or primary.lower() in SKIP_PRIMARY or not _usable(name, venue):
                continue
            seen.add(key)
            rows.append({"name": name, "who": str(event.get("artist") or "").strip(), "venue": venue,
                         "area": areas.get(venue.lower(), ""), "time": _clock(event.get("event_time")),
                         "primary": primary, "secondary": secondary})
        out[day_label(day)] = rows[:PER_DAY]
    return out


def events_block(city: str, today: date | None = None, fetch: Fetch = _get) -> str:
    """Prompt text listing the weekend's real events, or '' when the site could not be read or has none."""
    try:
        by_day = weekend_events(city, today, fetch)
    except Exception as e:  # noqa: BLE001 (the writer falls back to a guide without named events)
        log.warning("live events unavailable for %s: %s", city, e)
        return ""
    if not any(by_day.values()):
        return ""
    lines = [f"## Real {city.title()} events for the coming weekend (from WMV's own data, read today)",
             "Use ONLY these. Copy event names as written (you may drop a trailing 'ft. …' or a subtitle to fit the word "
             "limit); a venue may be shortened to its first words. Never invent an event, a time or a line-up. Leave out "
             "an event rather than guess a missing detail.",
             "Format: event | who | venue | area | time | category / sub-vibe"]
    for day, rows in by_day.items():
        lines.append(f"### {day}")
        lines += [" | ".join([r["name"], r["who"] or "-", r["venue"], r["area"] or "-", r["time"] or "-",
                              f"{r['primary']} / {r['secondary']}".strip(" /")]) for r in rows]
    return "\n".join(lines)
