"""Import the real script of every finished video (recovered_scripts/*.json) into the database.

One JSON file per video concept holds what the finished video contains: every line with its on-screen text, what is
seen, whether it is voiced and when it plays, plus the hooks, the files made and the project they came from. The
importer is idempotent and never overwrites a person's work:

* the backfilled script of a concept is replaced by a new version carrying the recovered draft, unless a person has
  edited it (any version that is neither the backfill version nor one this importer wrote);
* an approved script written on the site (the `NODE_FILES` ideas) keeps its wording: only timings, voiced flags,
  on-screen text and visuals are added where its lines match the recovered ones one to one;
* hooks on the idea are filled in (on-screen slab, visual, format, built) and added when missing, never deleted;
* the pieces named in `outputs` get cut, hook, city and the imported script version, and files that are not
  registered are reported, never created.
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import hook_scores, ideas_store, store
from .db import WMVDB

RECOVERED_DIR = Path(__file__).with_name("recovered_scripts")
CONCEPT_KEY = "video-concept:{}"
BACKFILL_LABEL = "backfill"  # label the backfill gives its scripts (scripts/backfill_ideas.py SCRIPT_LABEL)
ORIGIN = "recovered"
MERGE_ORIGIN = "recovered_merge"
SOURCE = "finished video"
# Files that belong to an idea written on the site instead of a catalogue concept: {file concept: (node id, a word
# the idea's title must contain)}.
NODE_FILES: dict[str, tuple[int, str]] = {"idea-864": (864, "friday")}
HOOK_LETTERS = "abcde"
CITIES = ("dubai", "bangalore")
_LINE_KEYS = ("say", "on_screen", "visual", "voiced", "at", "dur", "caption")
_LOOK_RE = re.compile(r"^on_screen_([A-Za-z0-9]+)$")
_HOOK_KEYS = ("say", "on_screen", "visual", "format", "voiced", "built")
_KNOWN_TOP = {"concept", "build_key", "project_dir", "voice", "music", "duration_s", "lines", "hooks", "outputs",
              "silent_gaps", "storyboards", "sources", "notes", "city_variants"}
_BUILT_HINTS = ("frames", "vo_dur", "built_in_full_video")


@dataclass
class Outcome:
    """What happened to one file; `line()` is the report line."""
    concept: str
    status: str = "skipped"  # imported | unchanged | skipped
    reason: str = ""
    script_id: int | None = None
    version: int | None = None
    hooks_added: list[str] = field(default_factory=list)
    hooks_filled: list[str] = field(default_factory=list)
    outputs_updated: int = 0
    unregistered: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return self.status == "imported" or bool(self.hooks_added or self.hooks_filled or self.outputs_updated)

    def line(self) -> str:
        parts = [f"{self.concept}: {self.status}" + (f" ({self.reason})" if self.reason else "")]
        if self.script_id is not None:
            parts.append(f"script {self.script_id}" + (f" v{self.version}" if self.version else ""))
        if self.hooks_added or self.hooks_filled:
            parts.append(f"hooks +{len(self.hooks_added)} filled {len(self.hooks_filled)}")
        if self.outputs_updated:
            parts.append(f"{self.outputs_updated} output rows updated")
        if self.unregistered:
            parts.append(f"{len(self.unregistered)} files not registered: {', '.join(self.unregistered)}")
        parts.extend(self.notes)
        return "; ".join(parts)


# ── reading the files ──

def load_files(directory: Path = RECOVERED_DIR) -> list[dict]:
    """Every recovered file in the folder, in name order (unreadable ones are left out)."""
    found = []
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("concept") and isinstance(data.get("lines"), list):
            found.append(data)
    return found


# ── building the draft (pure) ──

def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _line(raw: dict) -> dict:
    say = _text(raw.get("say"))
    line: dict[str, Any] = {"say": say, "on_screen": _text(raw.get("on_screen")), "visual": _text(raw.get("visual")),
                            "voiced": raw["voiced"] if isinstance(raw.get("voiced"), bool) else bool(say),
                            "at": _num(raw.get("at")), "dur": _num(raw.get("dur"))}
    if _text(raw.get("caption")):
        line["caption"] = _text(raw["caption"])
    extra = {k: v for k, v in raw.items() if k not in _LINE_KEYS and not _LOOK_RE.match(k)}
    if extra:
        line["extra"] = extra
    return line


def _looks(raw_lines: list[dict]) -> dict[str, list[str]]:
    """{'B': [on-screen text of each line in look B]} for files that built one script in several looks."""
    names = sorted({m.group(1) for raw in raw_lines for k in raw if (m := _LOOK_RE.match(k))})
    return {name: [_text(raw.get(f"on_screen_{name}")) for raw in raw_lines] for name in names}


def _built(raw: dict) -> bool | None:
    if isinstance(raw.get("built"), bool):
        return raw["built"]
    return True if any(raw.get(k) for k in _BUILT_HINTS) else None


def _hook(raw: dict) -> dict:
    say = _text(raw.get("say"))
    hook: dict[str, Any] = {"say": say, "on_screen": _text(raw.get("on_screen")), "visual": _text(raw.get("visual")),
                            "format": _text(raw.get("format")),
                            "voiced": raw["voiced"] if isinstance(raw.get("voiced"), bool) else bool(say)}
    built = _built(raw)
    if built is not None:
        hook["built"] = built
    return hook


def _hooks(data: dict) -> tuple[dict[str, dict], dict[str, dict]]:
    """({letter: hook in the draft shape}, {letter: the extra keys the draft shape has no place for})."""
    hooks, extras = {}, {}
    for key, raw in (data.get("hooks") or {}).items():
        letter = str(key).lower()
        if letter not in HOOK_LETTERS or not isinstance(raw, dict):
            continue
        hooks[letter] = _hook(raw)
        rest = {k: v for k, v in raw.items() if k not in _HOOK_KEYS}
        if rest:
            extras[letter] = rest
    return hooks, extras


def _recovered_block(data: dict, looks: dict, hook_extra: dict) -> dict:
    block = {k: data[k] for k in ("concept", "build_key", "project_dir", "voice", "music", "duration_s", "silent_gaps",
                                  "storyboards", "sources", "notes", "outputs", "city_variants") if data.get(k) is not None}
    block["source"] = SOURCE
    if looks:
        block["looks"] = looks
    if hook_extra:
        block["hook_extra"] = hook_extra
    extra = {k: v for k, v in data.items() if k not in _KNOWN_TOP}
    if extra:
        block["extra"] = extra
    return block


def build_draft(data: dict, base: dict) -> dict:
    """The recovered draft for a file, on top of `base` (the script's current draft: its title and any hook the file
    does not cover are kept). Same input, same output."""
    raw_lines = [ln for ln in data["lines"] if isinstance(ln, dict)]
    hooks, hook_extra = _hooks(data)
    declared = _num(data.get("duration_s"))
    draft: dict[str, Any] = {k: copy.deepcopy(v) for k, v in base.items() if k not in ("recovered", "_origin")}
    draft["conceptTitle"] = _text(base.get("conceptTitle")) or _text(data.get("concept"))
    draft["lines"] = [_line(raw) for raw in raw_lines]
    draft["hooks"] = {**(base.get("hooks") if isinstance(base.get("hooks"), dict) else {}), **hooks}
    if declared:
        draft["runtime_s"] = declared
    draft["recovered"] = _recovered_block(data, _looks(raw_lines), hook_extra)
    draft["_origin"] = ORIGIN
    return draft


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _same_text(a: str, b: str) -> bool:
    return _words(a) == _words(b)


def _similar(a: str, b: str) -> bool:
    """Two hook lines that say the same thing (the catalogue spells numbers as digits, the video as words)."""
    wa, wb = set(_words(a)), set(_words(b))
    return bool(wa and wb) and (wa == wb or len(wa & wb) / len(wa | wb) >= 0.6)


def merge_into_approved(draft: dict, data: dict) -> dict | None:
    """The approved draft with the recovered data added alongside, or None when its lines do not match the
    recovered ones one to one. Wording is never changed; on-screen text and visuals only fill empty fields."""
    raw_lines = [ln for ln in data["lines"] if isinstance(ln, dict)]
    mine = draft.get("lines") if isinstance(draft.get("lines"), list) else []
    if len(mine) != len(raw_lines) or not all(
            isinstance(m, dict) and _same_text(_text(m.get("say")), _text(r.get("say"))) for m, r in zip(mine, raw_lines)):
        return None
    merged = copy.deepcopy(draft)
    for line, raw in zip(merged["lines"], raw_lines):
        recovered = _line(raw)
        for key in ("on_screen", "visual", "caption"):
            if not _text(line.get(key)) and recovered.get(key):
                line[key] = recovered[key]
        line.update({k: recovered[k] for k in ("voiced", "at", "dur")})
        if "extra" in recovered:
            line["extra"] = recovered["extra"]
    _, hook_extra = _hooks(data)
    merged["recovered"] = _recovered_block(data, _looks(raw_lines), hook_extra)
    return merged


# ── what a script's versions say about who touched it ──

def _is_import(version: dict) -> bool:
    report = version.get("guardrail_report") or {}
    return report.get("origin") in (ORIGIN, MERGE_ORIGIN) and not report.get("edited") and not report.get("restored_from")


def _is_backfill(version: dict) -> bool:
    draft = version.get("draft") or {}
    return version["version"] == 1 and not (version.get("guardrail_report") or {}) and not draft.get("_edited")


def edited_by_person(versions: list[dict]) -> bool:
    """True when any version is neither the backfill's first one nor one this importer wrote."""
    return any(not (_is_import(v) or _is_backfill(v)) for v in versions)


def import_version(versions: list[dict]) -> int | None:
    """The newest version number this importer wrote, if any."""
    found = [v["version"] for v in versions if _is_import(v)]
    return max(found) if found else None


# ── the idea's hooks ──

def _fill_hook(existing: dict, wanted: dict) -> dict:
    """`existing` with the recovered slab, visual, format and built filled in where it has none (never overwritten)."""
    out = dict(existing)
    for key, source in (("sub", "on_screen"), ("visual", "visual"), ("format", "format")):
        if not _text(out.get(key)) and wanted.get(source):
            out[key] = wanted[source]
    if "built" in wanted and (out.get("built") is None or (wanted["built"] and not out["built"])):
        out["built"] = wanted["built"]
    return out


def sync_hooks(db: WMVDB, idea_id: int, hooks: dict[str, dict], outcome: Outcome) -> None:
    """Fill the idea's hooks from the recovered ones by letter and line, add the letters it lacks, delete nothing."""
    current = ideas_store.to_public(db.get_node(idea_id))["hooks"]
    by_id = {h["id"]: h for h in current}
    result = []
    for letter, wanted in hooks.items():
        have = by_id.get(letter)
        if have is None:
            if wanted["say"]:
                result.append({"id": letter, "type": "", "line": wanted["say"], "sub": wanted["on_screen"],
                               "visual": wanted["visual"], "format": wanted["format"],
                               **({"built": wanted["built"]} if "built" in wanted else {})})
                outcome.hooks_added.append(letter)
            continue
        if not _similar(have["line"], wanted["say"]):
            outcome.notes.append(f"hook {letter}: idea line differs from the video, left alone")
            continue
        filled = _fill_hook(have, wanted)
        if filled != have:
            by_id[letter] = filled
            outcome.hooks_filled.append(letter)
    if not (outcome.hooks_added or outcome.hooks_filled):
        return
    merged = [by_id[h["id"]] for h in current] + result
    ideas_store.update_idea(db, idea_id, {"hooks": merged})
    for hook in result:
        hook_scores.ensure(db, hook["line"])


# ── the pieces ──

def _output_changes(row: Any, spec: dict, script_id: int, version: int | None) -> dict:
    changes: dict[str, Any] = {}
    cut = _text(spec.get("cut"))
    if cut in ideas_store.OUTPUT_CUTS and cut and cut != row["cut"]:
        changes["cut"] = cut
    hook = _text(spec.get("hook"))
    if hook and hook != (row["hook_id"] or ""):
        changes["hook_id"] = hook
    city = _text(spec.get("city")).lower()
    if city in CITIES and city != row["city"]:
        changes["city"] = city
    if row["script_id"] is None:
        changes["script_id"] = script_id
    if version is not None and row["script_version"] != version and row["script_id"] in (None, script_id):
        changes["script_version"] = version
    return changes


def _city_taken(db: WMVDB, row: Any, city: str) -> bool:
    return db.conn.execute("SELECT 1 FROM idea_outputs WHERE kind=? AND key=? AND city=? AND design=? AND id!=?",
                           (row["kind"], row["key"], city, row["design"], row["id"])).fetchone() is not None


def sync_outputs(db: WMVDB, idea_id: int, script_id: int, version: int | None, outputs: dict, outcome: Outcome) -> None:
    """Fill cut, hook, city and script version on the registered pieces; list the files that are not registered."""
    for name, spec in outputs.items():
        rows = db.conn.execute("SELECT * FROM idea_outputs WHERE kind='video' AND key=?", (name,)).fetchall()
        if not rows:
            outcome.unregistered.append(name)
            continue
        for row in rows:
            if row["idea_id"] != idea_id:
                outcome.notes.append(f"{name} belongs to idea {row['idea_id']}, left alone")
                continue
            changes = _output_changes(row, spec if isinstance(spec, dict) else {}, script_id, version)
            if "city" in changes and _city_taken(db, row, changes["city"]):
                changes.pop("city")
            if changes:
                sets = ", ".join(f"{k}=?" for k in changes)
                db.conn.execute(f"UPDATE idea_outputs SET {sets} WHERE id=?", [*changes.values(), row["id"]])
                outcome.outputs_updated += 1
    db.conn.commit()


# ── one file ──

def _find_idea(db: WMVDB, data: dict) -> tuple[int | None, str]:
    concept = str(data["concept"])
    if concept in NODE_FILES:
        node_id, word = NODE_FILES[concept]
        row = db.get_node(node_id)
        if row is None or not ideas_store.is_feature_idea(row) or word not in str(row["title"]).lower():
            return None, f"node {node_id} is not the idea this file belongs to"
        return node_id, ""
    idea_id = ideas_store.find_by_key(db, CONCEPT_KEY.format(concept))
    return (idea_id, "") if idea_id is not None else (None, "no idea for this concept")


def _script_rows(db: WMVDB, idea_id: int) -> list[Any]:
    return db.conn.execute("SELECT id, status, created_via, label, style_id FROM scripts WHERE idea_id=? "
                           "AND COALESCE(kind,'reel')='reel' ORDER BY id", (idea_id,)).fetchall()


def _set_build_key(db: WMVDB, script_id: int, build_key: Any) -> None:
    key = _text(build_key)
    if key:
        db.conn.execute("UPDATE scripts SET build_key=? WHERE id=? AND COALESCE(build_key,'')!=?", (key, script_id, key))
        db.conn.commit()


def _write_version(db: WMVDB, script: Any, draft: dict, report: dict) -> int:
    return store.add_script_version(db, script["id"], draft, report, script["style_id"], status=script["status"])


def _import_backfilled(db: WMVDB, data: dict, idea_id: int, outcome: Outcome) -> int | None:
    scripts = [s for s in _script_rows(db, idea_id) if s["label"] == BACKFILL_LABEL and s["created_via"] == "backfill"]
    if not scripts:
        outcome.reason = "the idea has no backfilled script"
        return None
    script = scripts[0]
    outcome.script_id = script["id"]
    versions = store.get_script(db, script["id"])["versions"]  # type: ignore[index]
    if edited_by_person(versions):
        outcome.reason = "the script was edited by a person"
        return import_version(versions)
    latest = versions[-1]
    draft = build_draft(data, latest["draft"])
    if draft == latest["draft"] and _is_import(latest):
        outcome.status, outcome.version = "unchanged", latest["version"]
        return latest["version"]
    report = {"origin": ORIGIN, "source": SOURCE, "build_key": data.get("build_key")}
    outcome.version = _write_version(db, script, draft, report)
    outcome.status = "imported"
    return outcome.version


def _approved_script(db: WMVDB, idea_id: int) -> Any | None:
    found = [s for s in _script_rows(db, idea_id) if s["label"] != BACKFILL_LABEL and s["status"] in ("approved", "exported")]
    return found[-1] if found else None


def _merge_approved(db: WMVDB, data: dict, idea_id: int, outcome: Outcome) -> int | None:
    script = _approved_script(db, idea_id)
    if script is None:
        outcome.reason = "the idea has no approved script"
        return None
    outcome.script_id = script["id"]
    versions = store.get_script(db, script["id"])["versions"]  # type: ignore[index]
    done = import_version(versions)
    if done is not None and versions[-1]["version"] != done:
        outcome.reason = "the script was edited after the recovered data was added"
        return done
    merged = merge_into_approved(versions[-1]["draft"], data)
    if merged is None:
        outcome.reason = "the approved lines do not match the video's lines one to one"
        return None
    if merged == versions[-1]["draft"]:
        outcome.status, outcome.version = "unchanged", versions[-1]["version"]
        return versions[-1]["version"]
    report = {"origin": MERGE_ORIGIN, "source": SOURCE, "build_key": data.get("build_key")}
    outcome.version = _write_version(db, script, merged, report)
    outcome.status = "imported"
    return outcome.version


def import_file(db: WMVDB, data: dict) -> Outcome:
    """Import one recovered file. Never raises for a data problem: the outcome says why nothing was done."""
    store.ensure_schema(db)
    outcome = Outcome(concept=str(data["concept"]))
    idea_id, why = _find_idea(db, data)
    if idea_id is None:
        outcome.reason = why
        return outcome
    path = _merge_approved if outcome.concept in NODE_FILES else _import_backfilled
    version = path(db, data, idea_id, outcome)
    if outcome.script_id is None:
        return outcome
    _set_build_key(db, outcome.script_id, data.get("build_key"))
    hooks, _ = _hooks(data)
    sync_hooks(db, idea_id, hooks, outcome)
    sync_outputs(db, idea_id, outcome.script_id, version, data.get("outputs") or {}, outcome)
    ideas_store.refresh_stage(db, idea_id)
    return outcome


def import_all(db: WMVDB, directory: Path = RECOVERED_DIR) -> list[Outcome]:
    return [import_file(db, data) for data in load_files(directory)]
