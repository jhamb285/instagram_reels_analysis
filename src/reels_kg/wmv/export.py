"""Approved script → a `videos/_series/vo-scripts.json` entry (mirrors e.g. `vox2-guess`).

    {dir, slug, voice, music, _note, lines[{at, by, text, say?, speed, pin}],
     hooks{a|b|c: {frames, format, slabs, visual, source, style, lines[{at, by, text, say?}]}}}

`at` is cumulative at ~2.6 words/s (WMV_WORDS_PER_SECOND) with a 0.5 s gap between lines;
`text` is the caption (tokens stay as {{token}}, resolved at build time); `say` is added only
when the voice should read something different from the caption.
"""
from __future__ import annotations

import re

from . import config, store
from .db import WMVDB
from .guardrails import spoken_words

START_AT = 0.3
LINE_GAP = 0.5
SPEED = 1.15
DEFAULT_VOICE = "matilda"
DEFAULT_MUSIC = "s05"
HOOK_FRAMES_SHORT, HOOK_FRAMES_LONG = 110, 137  # 8 or 10 beats at ~131 BPM (vo-scripts.json rules)
EXPORTABLE = ("approved", "exported")

_SAY_SWAPS = ((re.compile(r"wheresmyvibe\.com", re.I), "wheres my vibe dot com"), (re.compile(r"\s*&\s*"), " and "),
              (re.compile(r"(\d)\s*%"), r"\1 percent"))


class ExportError(ValueError):
    pass


def slugify(text: str, max_len: int = 32) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return (slug[:max_len].rstrip("-") or "script")


def export_key(script_id: int, title: str) -> str:
    return f"studio-{script_id}-{slugify(title, 24)}"


def say_for(text: str) -> str | None:
    say = text
    for pattern, repl in _SAY_SWAPS:
        say = pattern.sub(repl, say)
    return say if say != text else None


def _line(at: float, text: str, extra: dict | None = None) -> dict:
    by = round(at + max(spoken_words(text), 1) / config.WMV_WORDS_PER_SECOND, 2)
    out: dict = {"at": round(at, 2), "by": by, "text": text}
    spoken = say_for(text)
    if spoken:
        out["say"] = spoken
    out.update(extra or {})
    return out


def timed_lines(says: list[str]) -> list[dict]:
    lines, at = [], START_AT
    for text in says:
        line = _line(at, text, {"speed": SPEED, "pin": True})
        lines.append(line)
        at = line["by"] + LINE_GAP
    return lines


def build_entry(script: dict) -> tuple[str, dict]:
    draft = script.get("draft") or {}
    title = draft.get("conceptTitle") or f"script {script['id']}"
    slug = slugify(title)
    key = export_key(script["id"], title)
    style = draft.get("style_id") or script.get("style_id")
    hooks = {}
    for letter in ("a", "b", "c", "d", "e"):
        hook = (draft.get("hooks") or {}).get(letter)
        if not hook or not hook.get("say"):
            continue
        line = _line(START_AT, hook["say"])
        hooks[letter] = {
            "frames": HOOK_FRAMES_LONG if line["by"] > 3.6 else HOOK_FRAMES_SHORT,
            "format": hook.get("type", ""),
            "slabs": [[hook.get("on_screen", ""), 0]],
            "visual": hook.get("visual", ""),
            "source": f"wmv-content script #{script['id']}",
            "style": style or "",
            "lines": [line],
        }
    entry = {
        "dir": f"WMV_Studio/{slug}",
        "slug": f"WMV_Studio_{slug}",
        "voice": DEFAULT_VOICE,
        "music": DEFAULT_MUSIC,
        "_note": (f"Exported from wmv-content script #{script['id']} ({script.get('origin', '')}); style {style or '?'}; "
                  f"hook pick {script.get('hook_pick') or '-'}; city {draft.get('city') or script.get('city') or 'dubai'}."),
        "lines": timed_lines([line.get("say", "") for line in draft.get("lines", [])
                              if line.get("say") and line.get("voiced", True)]),
        "hooks": hooks,
    }
    if script.get("hook_pick"):
        entry["_hook_pick"] = script["hook_pick"]
    return key, entry


def validate_entry(entry: dict) -> list[str]:
    """Shape check against the real vo-scripts.json schema (what build-vo.mjs reads)."""
    problems = []
    for key, kind in (("dir", str), ("voice", str), ("lines", list)):
        if not isinstance(entry.get(key), kind):
            problems.append(f"{key} must be {kind.__name__}")
    if entry.get("hooks") is not None and not isinstance(entry["hooks"], dict):
        problems.append("hooks must be dict")  # optional: some real entries (showreel) have none
    prev_by = 0.0
    for i, line in enumerate(entry.get("lines") or []):
        if not all(isinstance(line.get(k), (int, float)) for k in ("at", "by")) or not isinstance(line.get("text"), str):
            problems.append(f"lines[{i}] needs numeric at/by and text")
            continue
        if line["by"] <= line["at"] or line["at"] < prev_by:
            problems.append(f"lines[{i}] timing is not increasing")
        prev_by = line["by"]
    for letter, hook in (entry.get("hooks") or {}).items():
        if not (len(letter) == 1 and "a" <= letter <= "z"):
            problems.append(f"hooks.{letter} must be one lowercase letter")
        elif not isinstance(hook.get("lines"), list) or not hook["lines"]:
            problems.append(f"hooks.{letter} needs lines")
    return problems


def export_script(db: WMVDB, script_id: int) -> dict:
    store.ensure_schema(db)
    script = store.get_script(db, script_id, with_versions=False)
    if script is None:
        raise ExportError(f"script {script_id} not found")
    if script["status"] not in EXPORTABLE:
        raise ExportError(f"script {script_id} is {script['status']}; approve it before exporting")
    key, entry = build_entry(script)
    problems = validate_entry(entry)
    if problems:
        raise ExportError("; ".join(problems))
    return {"key": key, "entry": entry}


def export_all(db: WMVDB, statuses: tuple[str, ...] | None = None) -> dict:
    """{key: entry} for every script in `statuses` (default: approved and exported)."""
    store.ensure_schema(db)
    statuses = statuses or EXPORTABLE
    if not set(statuses) <= set(EXPORTABLE):
        raise ExportError(f"statuses must be within {EXPORTABLE}")
    marks = ",".join("?" * len(statuses))
    out = {}
    for row in db.conn.execute(f"SELECT id FROM scripts WHERE status IN ({marks}) AND COALESCE(kind, 'reel')='reel' ORDER BY id", statuses).fetchall():
        exported = export_script(db, int(row["id"]))
        out[exported["key"]] = exported["entry"]
    return out


def mark_exported(db: WMVDB, script_id: int, source: str = "web") -> dict:
    """approved → exported (idempotent for an already exported script)."""
    store.ensure_schema(db)
    script = store.get_script(db, script_id, with_versions=False)
    if script is None:
        raise ExportError(f"script {script_id} not found")
    if script["status"] not in EXPORTABLE:
        raise ExportError(f"script {script_id} is {script['status']}; only approved scripts can be marked exported")
    already = script["status"] == "exported"
    if not already:
        store.update_script(db, script_id, status="exported")
        db.add_feedback(script_id, "exported", reason_tag="", notes=None, source=source, target_kind="script")
    return {"script_id": script_id, "status": "exported", "key": build_entry(script)[0], "already": already}
