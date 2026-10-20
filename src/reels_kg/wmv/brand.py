"""WMV brand profile: replaces Kashify's 24-question creator persona (lib/persona/serialize.ts).

Built at runtime from the real sources (cached per process), falling back to the checked-in
brand.md when they are not on this machine (e.g. the server):
  - wmv-hyperframes/videos/WMV_ALL_SCRIPTS.md  "Brand rules every script follows"
  - wmv-hyperframes/CLAUDE.md                   copy + data rules
  - ~/.claude/skills/wmv-hooks/SKILL.md         picks, rejects, hook types, tone map, guardrails
  - Arpit's Vox script rules (2026-10-18)
  - videos/_series/vo-scripts.json              the {{tokens}} list
  - marketing/strategy/MASTER_ANGLES.md         the north star
`python -m reels_kg.wmv.brand` rewrites brand.md from the sources.
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

from . import config

SITE = "wheresmyvibe.com"
END_CARD_LINE = "Tonight is allowed."
CITIES = ("dubai", "bangalore")

# Tokens seen in vo-scripts.json plus the footnote token in CLAUDE.md; used when the file is absent.
DEFAULT_TOKENS = ("city", "city_venues_scanned", "city_weekend_events", "city_monday_posted", "city_venues_live",
                  "stories_last_run", "weekend_dates")

# Names that must never appear in copy (only Instagram is named). Collected from the marketing
# folder (MASTER_ANGLES, V1/V2 frameworks, Research_AJ): ticket platforms, maps apps, listings
# sites and other social networks. `True` = case-sensitive (the word is also an everyday word).
BRAND_NAMES: dict[str, bool] = {
    # ticket platforms / listings
    "BookMyShow": False, "Book My Show": False, "District": True, "SortMyScene": False, "Sort My Scene": False,
    "Platinumlist": False, "Platinum List": False, "Paytm Insider": False, "Insider": True, "HighApe": False,
    "Eventbrite": False, "Fever": True, "DICE": True, "Meetup": False, "AllEvents": False, "Skiddle": False,
    "Ticketmaster": False, "Resident Advisor": False, "Time Out": True, "TimeOut": False, "What's On": True,
    "Townscript": False, "Explara": False, "Virgin Megastore Tickets": False,
    # maps / food apps
    "Google Maps": False, "Apple Maps": False, "Waze": False, "Google": False, "Zomato": False, "Swiggy": False,
    # other social networks and messengers
    "TikTok": False, "Facebook": False, "WhatsApp": False, "Snapchat": False, "YouTube": False, "Twitter": False,
    "x.com": False, "Threads": True, "LinkedIn": False, "Reddit": False,
}

VOX_RULES = """- One idea per script. 5–7 short lines, about 35–40 s, under 100 spoken words.
- Simple, friendly, explainer-style and funny. Roast the behaviour, never the person.
- Never use the word "exhibit".
- Never claim features WMV doesn't have: no community or chat features, no crowd or "real-time vibe" data, no booking, no ticket sales. WMV finds what's on and links out.
- Copy may say WMV scans venues' Instagram stories and posts plus ticket platforms and social sites, every day. Only Instagram is named; the rest stay unbranded ("ticket platforms", "social sites", "your maps app").
- No "AI", no "download", no emojis, no app-store language (it is a free website).
- Every number the viewer reads as a fact is a {{token}} filled from live data at build time; narrative numbers are words used as jokes ("You follow twelve. Maybe.").
- Dubai and Bangalore only ({{city}}).
- End card, always: the payoff line → "Tonight is allowed." → wheresmyvibe.com.
- Favourite opener shape: guess-and-reveal ("Guess how many venues… How many do you follow?")."""

PRODUCT = """WMV ("Where's My Vibe") is a free website at wheresmyvibe.com — no app. Every day it reads every venue's Instagram stories and posts, plus ticket platforms and social sites, and puts everything on tonight and this weekend in Dubai and Bangalore on one map, sorted by vibe. You just pick."""

_lock = threading.Lock()
_cache: dict[str, str] = {}


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def md_section(text: str, heading: str) -> str:
    """Body of the first markdown heading matching `heading` (regex), up to the next heading of the same or higher level."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m and re.search(heading, m.group(2), re.I):
            level = len(m.group(1))
            out = []
            for nxt in lines[i + 1:]:
                h = re.match(r"^(#{1,6})\s", nxt)
                if (h and len(h.group(1)) <= level) or nxt.strip() == "---":
                    break
                out.append(nxt)
            return "\n".join(out).strip()
    return ""


def tokens_from_vo_scripts(text: str | None) -> list[str]:
    if not text:
        return list(DEFAULT_TOKENS)
    found = sorted(set(re.findall(r"\{\{([a-z_]+)\}\}", text)) - {"tokens"})
    for extra in ("weekend_dates",):
        if extra not in found:
            found.append(extra)
    return found or list(DEFAULT_TOKENS)


def _hook_types_table(section2: str) -> str:
    rows = [line for line in section2.splitlines() if line.startswith("|")]
    tone = next((line for line in section2.splitlines() if line.startswith("**Tone map")), "")
    three = next((line for line in section2.splitlines() if line.startswith("**Three elements")), "")
    return "\n".join([*rows, "", three, "", tone]).strip()


def build_from_sources() -> str | None:
    """Assemble the brand profile from the live sources; None when the core sources are missing."""
    hf = Path(config.HYPERFRAMES_ROOT)
    all_scripts = _read(hf / "videos/WMV_ALL_SCRIPTS.md")
    claude_md = _read(hf / "CLAUDE.md")
    hooks_skill = _read(Path(config.SKILLS_ROOT) / "wmv-hooks/SKILL.md")
    if not (all_scripts and hooks_skill):
        return None
    vo_scripts = _read(hf / "videos/_series/vo-scripts.json")
    angles = _read(Path(config.MARKETING_ROOT) / "strategy/MASTER_ANGLES.md") or ""

    brand_rules = md_section(all_scripts, r"^Brand rules")
    copy_rules = ""
    if claude_md:
        copy_rules = "\n".join(line for line in claude_md.splitlines()
                               if line.startswith("- Copy rules") or line.startswith("- **Every number")
                               or line.startswith("- Platform rows"))
    picks = md_section(hooks_skill, r"^1\. What the client")
    guardrails = md_section(hooks_skill, r"^3\. Guardrails")
    hook_types = _hook_types_table(md_section(hooks_skill, r"^2\. Hook system"))
    north_star = md_section(angles, r"North Star")
    tokens = tokens_from_vo_scripts(vo_scripts)

    parts = [
        "# WMV brand profile",
        "",
        "_Generated by `python -m reels_kg.wmv.brand` from WMV_ALL_SCRIPTS.md, wmv-hyperframes/CLAUDE.md, "
        "the wmv-hooks skill, Arpit's Vox rules, vo-scripts.json and MASTER_ANGLES.md. Injected into every "
        "script prompt as the speaker's brand profile._",
        "",
        "## What WMV is", PRODUCT,
        "",
        "## Brand rules every script follows", brand_rules,
        "",
        "## Vox script rules (Arpit, 2026-10-18)", VOX_RULES,
    ]
    if copy_rules:
        parts += ["", "## Copy and data rules (wmv-hyperframes/CLAUDE.md)", copy_rules]
    if north_star:
        parts += ["", "## North star (MASTER_ANGLES.md)", north_star]
    parts += [
        "", "## Hooks Arpit picks and rejects (wmv-hooks skill)", picks,
        "", "## Hook types, three elements, tone map (wmv-hooks skill)", hook_types,
        "", "## Guardrails (wmv-hooks skill)", guardrails,
        "", "## {{tokens}} (vo-scripts.json; filled from live counts at build time)",
        ", ".join(f"{{{{{t}}}}}" for t in tokens),
        "", "## End card", f"payoff line → \"{END_CARD_LINE}\" → {SITE}",
    ]
    return "\n".join(parts).strip() + "\n"


def brand_markdown(refresh: bool = False) -> str:
    """The brand block injected into prompts: live sources if present, else the checked-in brand.md."""
    with _lock:
        if refresh or "md" not in _cache:
            built = build_from_sources()
            if built is None:
                built = _read(Path(config.BRAND_MD)) or f"# WMV brand profile\n\n{PRODUCT}\n\n{VOX_RULES}\n"
            _cache["md"] = built
        return _cache["md"]


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def tokens(refresh: bool = False) -> list[str]:
    md = brand_markdown(refresh)
    section = md_section(md, r"\{\{tokens\}\}")
    found = re.findall(r"\{\{([a-z_]+)\}\}", section)
    return found or list(DEFAULT_TOKENS)


def write_brand_md(path: Path | None = None) -> Path:
    built = build_from_sources()
    if built is None:
        raise FileNotFoundError("WMV brand sources are not on this machine; brand.md left unchanged")
    target = Path(path or config.BRAND_MD)
    target.write_text(built, encoding="utf-8")
    clear_cache()
    return target


def node_block(db, node_id: int | None, label: str) -> str:
    """Body of an angle/persona/idea node, for the prompt (empty when absent)."""
    if not node_id:
        return ""
    row = db.get_node(node_id)
    if row is None:
        return ""
    meta = json.loads(row["meta_json"] or "{}")
    extras = []
    for key in ("hooks", "pitch", "psychology", "enemy", "emotion", "platforms"):
        if meta.get(key):
            extras.append(f"{key}: {meta[key] if isinstance(meta[key], str) else json.dumps(meta[key], ensure_ascii=False)}")
    body = (row["body"] or "").strip()
    return "\n".join([f"## {label}: {row['title']}", body, *extras]).strip()


if __name__ == "__main__":  # pragma: no cover
    print(f"wrote {write_brand_md()}")
