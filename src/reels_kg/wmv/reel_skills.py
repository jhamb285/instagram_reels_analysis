"""Claude skills made from saved reels: which skill each reel fed, grouped by skill category.

reel_skills.json lists every skill (name, category, what it does) with the codes of the reels it cites.
The skills themselves live on Arpit's Mac in ~/.claude/skills; the page only points at them by name.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

SKILLS_PATH = Path(__file__).with_name("reel_skills.json")


@lru_cache(maxsize=1)
def _data() -> dict:
    return json.loads(SKILLS_PATH.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _by_reel() -> dict[str, tuple[dict, ...]]:
    data = _data()
    found: dict[str, list[dict]] = {}
    for skill in data["skills"]:
        entry = {"name": skill["name"], "category": skill["category"],
                 "category_label": data["categories"][skill["category"]], "what": skill["what"]}
        for code in skill["reels"]:
            found.setdefault(code, []).append(entry)
    return {code: tuple(entries) for code, entries in found.items()}


def names() -> set[str]:
    return {skill["name"] for skill in _data()["skills"]}


def for_reel(shortcode: str | None) -> list[dict]:
    """The skills that cite this reel, in catalogue order."""
    return [dict(entry) for entry in _by_reel().get(shortcode or "", ())]


def catalog(saved_codes: set[str]) -> list[dict]:
    """Skill categories in page order, each with its skills and how many saved reels feed each one."""
    data = _data()
    groups = []
    for key, label in data["categories"].items():
        skills = [{"name": s["name"], "what": s["what"], "count": sum(code in saved_codes for code in s["reels"])}
                  for s in data["skills"] if s["category"] == key]
        if skills:
            groups.append({"name": key, "label": label, "skills": skills})
    return groups
