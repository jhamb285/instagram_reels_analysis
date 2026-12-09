"""What changed between two versions of a reel script, and how a rebuild of the video can be done.

`diff_drafts` compares two drafts line by line (and hook by hook) and says what was added, removed or reordered.
`choose_path` decides between the two build paths of docs/builder-api.md:

* voice: only the spoken words or the Voiced switch of lines that already exist changed, on a script that is tied to a
  real video project (`build_key`, `project_dir`) and whose lines can be mapped to the lines of vo-scripts.json.
  The Mac worker redoes the voice with no AI.
* ai: anything else (on-screen text, visuals, a line added, removed or moved, no project, no reliable line mapping).

Line numbers are the ones the owner sees (position in the draft, from 1). The recovered files number lines `n` in video
order, including on-screen-only beats; vo-scripts.json holds only the lines the importer mapped, so every draft line
needs a `script_line` (its 1-based place in the vo-scripts entry, or None for a beat that is not there). That is read,
in order, from the line's own `script_line`, from `extra.script_line` (the importer keeps unknown keys there), and, for a
draft whose lines lost both, from the recovered file of the same concept when it states `script_line` for every line
and has as many lines as the draft. Otherwise the mapping is unknown and the path is `ai`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

LINE_FIELDS = ("say", "on_screen", "visual", "voiced")
HOOK_FIELDS = ("say", "on_screen", "visual", "voiced")
VOICE_FIELDS = ("say", "voiced")
PROJECT_DIR_RE = re.compile(r"^videos/[A-Za-z0-9_][A-Za-z0-9_./-]*$")
_UNKNOWN = object()


@dataclass
class Diff:
    """Line-level changes plus the structural ones (a line or hook added, removed, or lines moved)."""
    changes: list[dict] = field(default_factory=list)
    added: list[int] = field(default_factory=list)       # line numbers in the new draft
    removed: list[int] = field(default_factory=list)     # line numbers in the old draft
    reordered: bool = False
    hooks_added: list[str] = field(default_factory=list)
    hooks_removed: list[str] = field(default_factory=list)

    @property
    def structural(self) -> bool:
        return bool(self.added or self.removed or self.reordered or self.hooks_added or self.hooks_removed)

    @property
    def empty(self) -> bool:
        return not self.changes and not self.structural

    def as_dict(self) -> dict:
        return {"changes": self.changes, "added": self.added, "removed": self.removed, "reordered": self.reordered,
                "hooks_added": self.hooks_added, "hooks_removed": self.hooks_removed}


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def line_voiced(line: dict) -> bool:
    flag = line.get("voiced")
    return flag if isinstance(flag, bool) else bool(_text(line.get("say")))


def _value(item: dict, name: str) -> Any:
    return line_voiced(item) if name == "voiced" else _text(item.get(name))


def _lines(draft: dict | None) -> list[dict]:
    raw = (draft or {}).get("lines")
    return [ln for ln in raw if isinstance(ln, dict)] if isinstance(raw, list) else []


def _extra(line: dict) -> dict:
    extra = line.get("extra")
    return extra if isinstance(extra, dict) else {}


def _ident(line: dict) -> int | None:
    n = _extra(line).get("n")
    return n if isinstance(n, int) and not isinstance(n, bool) else None


def _idents(lines: list[dict]) -> list[int] | None:
    """The recovered line numbers of every line, when each has one and they are all different."""
    found = [_ident(ln) for ln in lines]
    if any(x is None for x in found) or len(set(found)) != len(found):
        return None
    return found  # type: ignore[return-value]


def _line_changes(old: dict, new: dict, number: int) -> list[dict]:
    out = []
    for name in LINE_FIELDS:
        before, after = _value(old, name), _value(new, name)
        if before != after:
            out.append({"target": f"line {number}", "field": name, "before": before, "after": after})
    return out


def _pairs(old: list[dict], new: list[dict], diff: Diff) -> list[tuple[dict, dict, int]]:
    """Match old lines to new lines: by recovered line number when both drafts carry it, else by position."""
    old_ids, new_ids = _idents(old), _idents(new)
    if old_ids is not None and new_ids is not None:
        by_old = dict(zip(old_ids, old))
        diff.added = [i + 1 for i, n in enumerate(new_ids) if n not in by_old]
        diff.removed = [i + 1 for i, n in enumerate(old_ids) if n not in set(new_ids)]
        kept_old = [n for n in old_ids if n in set(new_ids)]
        kept_new = [n for n in new_ids if n in by_old]
        diff.reordered = kept_old != kept_new
        return [(by_old[n], new[i], i + 1) for i, n in enumerate(new_ids) if n in by_old]
    common = min(len(old), len(new))
    diff.added = list(range(common + 1, len(new) + 1))
    diff.removed = list(range(common + 1, len(old) + 1))
    return [(old[i], new[i], i + 1) for i in range(common)]


def _hooks(draft: dict | None) -> dict[str, dict]:
    raw = (draft or {}).get("hooks")
    return {str(k).upper(): v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}


def _hook_changes(old: dict[str, dict], new: dict[str, dict], diff: Diff) -> list[dict]:
    diff.hooks_added = sorted(set(new) - set(old))
    diff.hooks_removed = sorted(set(old) - set(new))
    out = []
    for letter in sorted(set(old) & set(new)):
        for name in HOOK_FIELDS:
            before, after = _value(old[letter], name), _value(new[letter], name)
            if before != after:
                out.append({"target": f"hook {letter}", "field": name, "before": before, "after": after})
    return out


def diff_drafts(old: dict | None, new: dict | None) -> Diff:
    """What a person changed between two drafts of one reel script."""
    diff = Diff()
    old_lines, new_lines = _lines(old), _lines(new)
    for before, after, number in _pairs(old_lines, new_lines, diff):
        diff.changes.extend(_line_changes(before, after, number))
    diff.changes.extend(_hook_changes(_hooks(old), _hooks(new), diff))
    return diff


# ── scoping a diff to one piece ──

def scope_to_piece(diff: Diff, cut: str, hook_id: str) -> Diff:
    """Only what the piece's video contains: a hook cut has its own hook (the body follows it); every other cut has
    the lines only (the full video carries hook A as its first line). Structural line changes always count."""
    wanted = f"hook {str(hook_id).upper()}" if cut == "hook" and hook_id else None
    keep = [c for c in diff.changes if not c["target"].startswith("hook ") or c["target"] == wanted]
    hook_ids = {wanted.split()[1]} if wanted else set()
    return Diff(changes=keep, added=diff.added, removed=diff.removed, reordered=diff.reordered,
                hooks_added=[h for h in diff.hooks_added if h in hook_ids],
                hooks_removed=[h for h in diff.hooks_removed if h in hook_ids])


# ── the line mapping to vo-scripts.json ──

@lru_cache(maxsize=64)
def _recovered_lines(concept: str) -> tuple | None:
    """The `script_line` of each line of the recovered file for `concept`, or None when it does not state them all."""
    from . import recovered  # late: recovered imports ideas_store

    for data in recovered.load_files():
        if str(data.get("concept")) != concept:
            continue
        raw = [ln for ln in data["lines"] if isinstance(ln, dict)]
        if raw and all("script_line" in ln for ln in raw):
            return tuple(ln["script_line"] if isinstance(ln["script_line"], int) else None for ln in raw)
    return None


def _own_mapping(line: dict) -> Any:
    if "script_line" in line:
        value = line["script_line"]
    elif "script_line" in _extra(line):
        value = _extra(line)["script_line"]
    else:
        return _UNKNOWN
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else None


def script_line_map(draft: dict | None) -> list[int | None] | None:
    """For each draft line: its 1-based place among the lines of its vo-scripts.json entry, or None when it is an
    on-screen beat that is not in that file. None for the whole result when any line's place cannot be known."""
    lines = _lines(draft)
    if not lines:
        return None
    own = [_own_mapping(ln) for ln in lines]
    if all(m is not _UNKNOWN for m in own):
        return own  # type: ignore[return-value]
    concept = _text(((draft or {}).get("recovered") or {}).get("concept")) if isinstance((draft or {}).get("recovered"), dict) else ""
    mapped = _recovered_lines(concept) if concept else None
    if mapped is not None and len(mapped) == len(lines):
        return list(mapped)
    return None


# ── the build path ──

def project_of(draft: dict | None) -> str:
    """The wmv-hyperframes project folder the script was recovered from ('' when it has none or it looks wrong)."""
    block = (draft or {}).get("recovered")
    folder = _text(block.get("project_dir")) if isinstance(block, dict) else ""
    return folder if PROJECT_DIR_RE.match(folder) else ""


def choose_path(draft: dict | None, build_key: str | None, diff: Diff) -> tuple[str, str]:
    """('voice' | 'ai', one short reason). Voice needs the whole list in the module docstring."""
    if not _text(build_key) or not project_of(draft):
        return "ai", "the script is not tied to a video project"
    if diff.structural:
        return "ai", "a line or hook was added, removed or moved"
    if not diff.changes:
        return "ai", "nothing changed"
    if any(c["field"] not in VOICE_FIELDS for c in diff.changes):
        return "ai", "on-screen text or a visual changed"
    mapping = script_line_map(draft)
    if mapping is None:
        return "ai", "the lines cannot be matched to the video project's voice script"
    for c in diff.changes:
        if c["target"].startswith("line ") and mapping[int(c["target"].split()[1]) - 1] is None:
            return "ai", f"{c['target']} is an on-screen beat that is not in the voice script"
    return "voice", "only spoken words or the voiced switch changed"


# ── the worker's view of a draft ──

def worker_draft(draft: dict | None) -> dict:
    """The draft in the shape of docs/builder-api.md: numbered lines with `script_line` and token captions, hooks by
    upper-case letter."""
    mapping = script_line_map(draft)
    lines = []
    for i, line in enumerate(_lines(draft)):
        item: dict[str, Any] = {"n": i + 1, "say": _text(line.get("say")), "on_screen": _text(line.get("on_screen")),
                                "visual": _text(line.get("visual")), "voiced": line_voiced(line),
                                "at": line.get("at"), "dur": line.get("dur")}
        if mapping is not None:
            item["script_line"] = mapping[i]
        if _text(line.get("caption")):
            item["caption"] = _text(line["caption"])
        lines.append(item)
    hooks = {k: {"say": _text(h.get("say")), "on_screen": _text(h.get("on_screen")), "voiced": line_voiced(h)}
             for k, h in _hooks(draft).items()}
    return {"lines": lines, "hooks": hooks}


# ── plain sentences for the page ──

def _quote(value: Any) -> str:
    return f"“{value}”"


def describe_change(change: dict) -> str:
    """One plain sentence, e.g. `Line 2: now voiced`, `Line 5 on screen: "A" -> "B"`."""
    target = change["target"][:1].upper() + change["target"][1:]
    name, before, after = change["field"], change["before"], change["after"]
    if name == "voiced":
        return f"{target}: now voiced" if after else f"{target}: no longer voiced"
    label = {"say": "voice", "on_screen": "on screen", "visual": "visual"}[name]
    if name == "visual":
        return f"{target} visual: {_quote(after) if after else 'cleared'}"
    return f"{target} {label}: {_quote(before) if before else 'empty'} → {_quote(after) if after else 'empty'}"


def describe_diff(diff: Diff) -> list[str]:
    out = [describe_change(c) for c in diff.changes]
    out += [f"Line {n} added" for n in diff.added] + [f"Line {n} removed" for n in diff.removed]
    if diff.reordered:
        out.append("Lines were moved")
    out += [f"Hook {h} added" for h in diff.hooks_added] + [f"Hook {h} removed" for h in diff.hooks_removed]
    return out
