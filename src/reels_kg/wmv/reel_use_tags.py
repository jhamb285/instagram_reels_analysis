"""Use tags on the Reels page: what to do with a saved reel (recreate it, borrow from it, turn it into a skill).

This is a second axis next to the topic groups in reel_groups. A reel's tag is, in order:
the tag Arpit set on the page (table `reel_use_tags`), the reviewed tag in reel_use_tags.json,
else a default from its topic group. Reels the viral finder found default to "recreate".
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from .db import WMVDB

TAGS_PATH = Path(__file__).with_name("reel_use_tags.json")
UNTAGGED = "untagged"
VIRAL = "viral"  # not a use: a badge and filter for reels the viral finder found
VIRAL_LABEL = "Viral"
USES: dict[str, dict[str, str]] = {
    "recreate": {"label": "Recreate", "hint": "Remake this as our own reel or carousel"},
    "inspiration": {"label": "Inspiration", "hint": "Borrow the look, tone or idea"},
    "skill": {"label": "Skill", "hint": "A method or tool to build into a Claude skill"},
    "reference": {"label": "Reference", "hint": "Background reading, nothing to make from it"},
}
_GROUP_DEFAULT = {"wmv_ideas": "recreate", "visual_style": "inspiration", "reel_structure": "skill",
                  "marketing": "skill", "ai_skills": "skill", "startup_ai": "reference"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS reel_use_tags (
    shortcode  TEXT PRIMARY KEY,
    use        TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
"""


class UseTag(NamedTuple):
    use: str
    source: str  # "you" (set on the page), "reviewed" (the json file), "auto" (a default), "" (untagged)


@lru_cache(maxsize=1)
def _reviewed() -> dict[str, str]:
    tags = json.loads(TAGS_PATH.read_text(encoding="utf-8"))["tags"]
    return {code: use for use, codes in tags.items() if use in USES for code in codes}


def labels() -> dict[str, str]:
    """Tag key → display label, in page order, with the catch-all last."""
    return {**{key: value["label"] for key, value in USES.items()}, UNTAGGED: "To tag"}


def hint(key: str) -> str:
    if key == VIRAL:
        return "Beat its creator's normal views (found by the viral finder)"
    return USES.get(key, {}).get("hint", "Not tagged yet")


def overrides(db: WMVDB) -> dict[str, str]:
    return {row["shortcode"]: row["use"] for row in db.conn.execute("SELECT shortcode, use FROM reel_use_tags")}


def viral_finds(db: WMVDB) -> dict[str, dict]:
    """Reels the viral finder flagged, by shortcode, for the "N× normal" badge."""
    rows = db.conn.execute("SELECT shortcode, handle, views, median_views, score FROM viral_finds")
    return {row["shortcode"]: {"handle": row["handle"], "views": row["views"], "median_views": row["median_views"],
                               "score": row["score"]} for row in rows}


def resolve(shortcode: str | None, group: str, set_by_hand: dict[str, str], viral: bool = False) -> UseTag:
    code = shortcode or ""
    if code and set_by_hand.get(code) in USES:
        return UseTag(set_by_hand[code], "you")
    if code and code in _reviewed():
        return UseTag(_reviewed()[code], "reviewed")
    if viral:
        return UseTag("recreate", "auto")
    if group in _GROUP_DEFAULT:
        return UseTag(_GROUP_DEFAULT[group], "auto")
    return UseTag(UNTAGGED, "")


def set_use(db: WMVDB, shortcode: str, use: str) -> None:
    """Save the tag chosen on the page; an empty `use` clears it, back to the reviewed or default tag."""
    if not use:
        db.conn.execute("DELETE FROM reel_use_tags WHERE shortcode=?", (shortcode,))
    elif use not in USES:
        raise ValueError(f"Unknown tag '{use}'. Use one of: {', '.join(USES)}")
    else:
        db.conn.execute(
            "INSERT INTO reel_use_tags(shortcode, use) VALUES(?, ?) ON CONFLICT(shortcode) DO UPDATE SET "
            "use=excluded.use, updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')", (shortcode, use))
    db.conn.commit()
