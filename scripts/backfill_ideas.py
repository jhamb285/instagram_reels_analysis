"""Turn everything that already exists into numbered ideas (idempotent).

Usage: python3 scripts/backfill_ideas.py [--dry-run] [--db PATH] [--library-dir PATH] [--specs-dir PATH]
                                         [--series-map PATH] [--catalog PATH] [--hook-bank PATH] [--page PATH]
                                         [--recovered-dir PATH]

Sources, each keyed by `external_key` so a second run changes nothing:
  a. video concepts (library_catalog.json) -> ideas, a reel script each, one output per catalogue video
  b. carousel specs and rendered carousels -> an idea per carousel id, a carousel script per city, outputs
  c. carousel_series_map.json concepts with no spec yet -> ideas at stage "idea"
  d. hook_bank.json data hooks -> ideas (pick state copied from library_notes)
  e. scripts with no idea -> an idea each (linked to the reference's reel when there is one)
  f. discover ideas (source_file wmv:ideas) -> numbered, origin discover
  g. the hook-score blob embedded in static/library.html -> table hook_scores
  h. recovered_scripts/*.json (the real script of each finished video) -> the backfilled scripts, hooks, pieces
Numbers go oldest first: video concepts, carousels by id, data hooks, script-derived, discover by date.
Existing idea fields are never overwritten, only filled when empty. --dry-run runs on a copy of the DB.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from reels_kg.wmv import (carousel_studio, config, coverage, hook_scores, ideas_store, library, recovered,  # noqa: E402
                          store)
from reels_kg.wmv.db import WMVDB  # noqa: E402

PACKAGE = ROOT / "src/reels_kg/wmv"
DEFAULT_SERIES_MAP = PACKAGE / "carousel_series_map.json"
DEFAULT_PAGE = PACKAGE / "static/library.html"
SCRIPT_LABEL = "backfill"
CITIES = carousel_studio.CITIES
MOTION_RANK = {"none": 0, "cover": 1, "all": 2}


@dataclass
class Report:
    created: Counter = field(default_factory=Counter)
    updated: Counter = field(default_factory=Counter)
    notes: list[str] = field(default_factory=list)
    recovered: list[str] = field(default_factory=list)  # one line per recovered concept

    def total(self, which: Counter) -> int:
        return sum(which.values())


@dataclass
class Options:
    db_path: Path
    library_dir: Path
    specs_dirs: list[Path]
    series_map: Path = DEFAULT_SERIES_MAP
    catalog: Path = library.CATALOG_PATH
    hook_bank: Path = library.HOOK_BANK_PATH
    page: Path = DEFAULT_PAGE
    recovered_dir: Path = recovered.RECOVERED_DIR


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ── idea upsert (create, or fill what is empty) ──

def _fill_patch(current: dict, wanted: dict) -> dict:
    patch = {}
    for key, value in wanted.items():
        if key == "title" or value in (None, "", [], {}):
            continue
        have = current.get(key)
        if have in (None, "", [], {}):
            patch[key] = value
    return patch


def upsert_idea(db: WMVDB, report: Report, key: str, title: str, aliases: tuple[str, ...] = (),
                origin: str = "backfill", **fields) -> int:
    """Create the idea for `key`, or fill its empty fields. A key in `aliases` is adopted and renamed to `key`."""
    idea_id = ideas_store.find_by_key(db, key)
    if idea_id is None:
        for old in aliases:
            idea_id = ideas_store.find_by_key(db, old)
            if idea_id is not None:
                break
    if idea_id is None:
        report.created["ideas"] += 1
        return ideas_store.create_idea(db, title, external_key=key, origin=origin, **fields)
    current = ideas_store.to_public(db.get_node(idea_id))
    patch = _fill_patch(current, fields)
    if current["external_key"] != key:
        patch["external_key"] = key
    if patch and ideas_store.update_idea(db, idea_id, patch):
        report.updated["ideas"] += 1
    return idea_id


def _add_output(db: WMVDB, report: Report, idea_id: int, kind: str, key: str, city: str, design: str,
                motion: str, script_id: int | None, number: int | None = None, cut: str | None = None,
                hook_id: str | None = None) -> None:
    if kind == "video":  # a video's city may have been filled in since (recovered scripts): same piece, keep its city
        known = db.conn.execute("SELECT city FROM idea_outputs WHERE kind='video' AND key=? AND design=? ORDER BY id LIMIT 1",
                                (key, design)).fetchone()
        city = known["city"] if known else city
    row = db.conn.execute("SELECT idea_id, script_id, motion FROM idea_outputs WHERE kind=? AND key=? AND city=? "
                          "AND design=?", (kind, key, city, design)).fetchone()
    if row is not None and (row["idea_id"], row["script_id"] or script_id, row["motion"]) == (idea_id, script_id, motion):
        return
    ideas_store.add_output(db, idea_id, kind, key, city, design, motion, script_id, number, cut=cut, hook_id=hook_id)
    (report.updated if row is not None else report.created)["outputs"] += 1


def _script(db: WMVDB, report: Report, idea_id: int, kind: str, city: str | None, draft: dict, status: str,
            style_id: str | None) -> int | None:
    """One backfilled script per (idea, kind, city); never touched again once it exists."""
    row = db.conn.execute("SELECT id FROM scripts WHERE idea_id=? AND COALESCE(kind,'reel')=? AND label=? "
                          "AND COALESCE(city,'')=?", (idea_id, kind, SCRIPT_LABEL, city or "")).fetchone()
    if row is not None:
        return int(row["id"])
    script_id = store.create_script(db, "idea", idea_id=idea_id, city=city, created_via="backfill", kind=kind,
                                    label=SCRIPT_LABEL)
    store.add_script_version(db, script_id, draft, {}, style_id, status=status)
    report.created["scripts"] += 1
    return script_id


# ── a. video concepts ──

def _concept_hooks(concept: dict) -> list[dict]:
    return [{"id": str(h.get("hook", "")).lower(), "type": "", "line": h.get("line", ""), "sub": "",
             "built": bool(h.get("built")), "pick": bool(h.get("pick"))} for h in concept.get("hooks", [])]


def _concept_line(line: dict) -> dict:
    """A spoken line, or a screen-only beat (`screen` in the catalogue) kept as on_screen text."""
    out = {"say": line["say"]} if line.get("say") else {}
    if line.get("screen"):
        out["on_screen"] = line["screen"]
    return out


def backfill_video_concepts(db: WMVDB, opts: Options, report: Report) -> None:
    catalog = _load_json(opts.catalog)
    numbers = ideas_store.video_catalogue_numbers(catalog)
    items: dict[str, list[dict]] = {}
    for item in catalog["items"]:
        items.setdefault(item["concept"], []).append(item)
    for concept in catalog["concepts"]:
        mine = items.get(concept["id"], [])
        idea_id = upsert_idea(
            db, report, f"video-concept:{concept['id']}", concept["name"], content_type="reel",
            pitch=concept.get("idea", ""), format="video concept", hooks=_concept_hooks(concept),
            notes=f"Library concept {concept['code']}", extra={"concept_id": concept["id"], "code": concept["code"]})
        style = mine[0]["style"] if mine else None
        script_id = None
        if concept.get("script"):
            hooks = {h["id"]: {"say": h["line"]} for h in _concept_hooks(concept) if h["id"] in ("a", "b", "c")}
            draft = {"conceptTitle": concept["name"], "lines": [_concept_line(line) for line in concept["script"]],
                     "hooks": hooks}
            # Already built, so 'exported': 'approved' would queue these videos for a second build.
            script_id = _script(db, report, idea_id, "reel", None, draft, "exported", style)
        for item in mine:
            _add_output(db, report, idea_id, "video", item["file"], "", item["style"], "", script_id, numbers[item["file"]],
                        item["kind"], item.get("hook", ""))
        _refresh(db, report, idea_id)


def backfill_piece_numbers(db: WMVDB, opts: Options, report: Report) -> None:
    """Number every piece that has no seq yet under its idea (17.1, 17.2...); numbered pieces are never touched."""
    count = ideas_store.assign_piece_seqs(db, _load_json(opts.catalog))
    if count:
        report.updated["piece_numbers"] += count


def _refresh(db: WMVDB, report: Report, idea_id: int) -> None:
    before = ideas_store.to_public(db.get_node(idea_id))["stage"]
    if ideas_store.refresh_stage(db, idea_id) != before:
        report.updated["stages"] += 1


# ── b + c. carousels ──

def load_specs(dirs: list[Path]) -> dict[str, dict[str, dict]]:
    """{carousel id: {city: spec}} from every specs dir (the first dir that has a file wins)."""
    found: dict[str, dict[str, dict]] = {}
    for base in dirs:
        for path in sorted(base.glob("*.json")) if base.is_dir() else []:
            match = carousel_studio.SPEC_FILE_RE.match(path.name)
            if not match or path.is_symlink():
                continue
            try:
                spec = _load_json(path)
            except (OSError, ValueError):
                continue
            if isinstance(spec.get("slides"), list):
                found.setdefault(match.group(1), {}).setdefault(match.group(2), spec)
    return found


def _first_line(text: str) -> str:
    return next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")[:240]


def _carousel_fields(cid: str, specs: dict[str, dict], entry: dict | None, concept: dict | None) -> dict:
    ordered = [specs[c] for c in CITIES if c in specs] + [s for c, s in specs.items() if c not in CITIES]
    first = ordered[0] if ordered else {}
    entry, concept = entry or {}, concept or {}
    pick = lambda key: first.get(key) or entry.get(key) or concept.get(key) or ""  # noqa: E731
    cities = [c for c in CITIES if c in specs or c in entry.get("cities", {})]
    hooks = [{"id": h.get("id", ""), "type": h.get("type", ""), "line": h.get("cover", ""), "sub": h.get("sub") or ""}
             for h in first.get("hooks", []) if isinstance(h, dict)]
    return {"content_type": "carousel", "series": str(pick("series") or cid[:1]).upper(), "storyline": pick("shape"),
            "format": pick("mechanic"), "angle": pick("angle"), "pillar": pick("pillar"), "persona": pick("persona"),
            "pitch": _first_line(first.get("caption", "")) or concept.get("premise", ""),
            "city_scope": ",".join(cities), "hooks": hooks,
            "extra": {"date_bound": bool(first.get("date_bound") or entry.get("date_bound"))}}


def _best_motion(levels: list[str]) -> str:
    return max(levels or ["none"], key=lambda m: MOTION_RANK.get(m, 0))


def _site_owner(db: WMVDB, cid: str) -> tuple[int, dict[str, int]] | None:
    """The idea whose own carousel script (written on the site, not backfilled) has this carousel id, with that
    idea's script per city. None when the carousel only exists as kit specs and rendered folders."""
    rows = db.conn.execute(
        "SELECT s.id, s.idea_id, s.city, s.draft_json FROM scripts s JOIN nodes n ON n.id = s.idea_id "
        "WHERE s.kind='carousel' AND s.status != 'rejected' AND COALESCE(s.created_via,'') != 'backfill' "
        "ORDER BY s.id").fetchall()
    owned = [r for r in rows if _spec_id(r["draft_json"]) == cid]
    if not owned:
        return None
    idea_id = int(owned[0]["idea_id"])
    return idea_id, {r["city"]: int(r["id"]) for r in owned if int(r["idea_id"]) == idea_id and r["city"]}


def _spec_id(draft_json: str | None) -> str | None:
    try:
        draft = json.loads(draft_json or "{}")
    except ValueError:
        return None
    return draft.get("id") if isinstance(draft, dict) else None


def backfill_carousels(db: WMVDB, opts: Options, report: Report) -> dict:
    """Carousel ideas from specs + rendered folders + the series map. Returns {'with_spec': n, 'map_only': n}."""
    specs = load_specs(opts.specs_dirs)
    rendered = library.carousels()
    concepts = {c["id"]: c for c in _load_json(opts.series_map)["concepts"]} if opts.series_map.is_file() else {}
    pairs: dict[str, list[dict]] = {}
    for pair in carousel_studio.rendered_pairs():
        pairs.setdefault(pair["script_id"], []).append(pair)
    spec_ids = set(specs) | set(rendered)
    covered = {cid.split("-")[0] for cid in spec_ids}
    work = [(cid, "spec") for cid in spec_ids] + [(c, "map") for c in concepts if c not in covered]
    for cid, kind in sorted(work):
        if kind == "map":
            upsert_idea(db, report, f"carousel:{cid}", concepts[cid]["title"], **_map_fields(concepts[cid]))
            continue
        owner = _site_owner(db, cid)
        if owner is not None:  # written on the site from an idea: its renders belong to that idea, not a new one
            for pair in pairs.get(cid, []):
                _add_output(db, report, owner[0], "carousel", cid, pair["city"], pair["design"],
                            _best_motion(pair["levels"]), owner[1].get(pair["city"]))
            _refresh(db, report, owner[0])
            continue
        entry = rendered.get(cid)
        concept = concepts.get(cid.split("-")[0])
        title = (specs.get(cid, {}).get("title") or (entry or {}).get("title") or (concept or {}).get("title") or cid)
        idea_id = upsert_idea(db, report, f"carousel:{cid}", title, aliases=(f"carousel:{cid.split('-')[0]}",),
                              **_carousel_fields(cid, specs.get(cid, {}), entry, concept))
        script_ids = {}
        for city in [c for c in CITIES if c in specs.get(cid, {})]:
            has_render = bool(entry and city in entry["cities"] and entry["cities"][city]["styles"])
            script_ids[city] = _script(db, report, idea_id, "carousel", city, specs[cid][city],
                                       "approved" if has_render else "in_review", None)
        for pair in sorted(pairs.get(cid, []), key=lambda p: (CITIES.index(p["city"]) if p["city"] in CITIES else 9,
                                                                p["city"], p["design"])):
            _add_output(db, report, idea_id, "carousel", cid, pair["city"], pair["design"],
                        _best_motion(pair["levels"]), script_ids.get(pair["city"]))
        _refresh(db, report, idea_id)
    return {"with_spec": len(spec_ids), "map_only": len([w for w in work if w[1] == "map"]), "map_total": len(concepts)}


def _map_fields(concept: dict) -> dict:
    return {"content_type": "carousel", "series": concept["series"], "storyline": concept["shape"],
            "format": concept["mechanic"], "angle": concept["angle"], "pillar": concept["pillar"],
            "persona": concept["persona"], "pitch": concept["premise"], "city_scope": ",".join(CITIES),
            "notes": f"Series {concept['series']} ({concept['series_name']}). Styles: {concept['styles']}.",
            "extra": {"date_bound": bool(concept["date_bound"]), "map_id": concept["id"]}}


# ── d. data hooks ──

def backfill_data_hooks(db: WMVDB, opts: Options, report: Report) -> None:
    picks = library.notes(db)
    for hook in _load_json(opts.hook_bank)["hooks"]:
        lines = [("slab", f"{hook.get('slab1', '')} {hook.get('slab2', '')}".strip()), ("vo", hook.get("vo", ""))]
        hooks = [{"id": letter, "type": kind, "line": line, "sub": ""} for letter, (kind, line) in zip("ab", lines) if line]
        notes = "\n".join(f"{label}: {hook[k]}" for label, k in (("Fact", "fact"), ("When", "when"), ("Why", "why"))
                          if hook.get(k))
        upsert_idea(db, report, f"datahook:{hook['id']}", hook.get("vo") or hook["id"], content_type="reel",
                    format="data hook", pitch=hook.get("visual", ""), city_scope=hook.get("city", ""),
                    emotion=hook.get("emotion", ""), hooks=hooks, notes=notes,
                    pick=picks.get(library.HOOK_PICK_PREFIX + hook["id"], {}).get("text", ""),
                    extra={"hook_bank_id": hook["id"], "len": hook.get("len", ""), "type": hook.get("type", ""),
                           "data": hook.get("data", "")})


# ── e. scripts without an idea ──

def backfill_orphan_scripts(db: WMVDB, report: Report) -> None:
    rows = db.conn.execute("SELECT id, reference_id, draft_json, style_id FROM scripts WHERE idea_id IS NULL "
                           "AND COALESCE(kind,'reel')='reel' ORDER BY id").fetchall()
    for row in rows:
        draft = json.loads(row["draft_json"] or "{}")
        title = draft.get("conceptTitle") or f"Script {row['id']}"
        hooks = [{"id": k, "type": "", "line": h.get("say", ""), "sub": h.get("on_screen", "")}
                 for k, h in (draft.get("hooks") or {}).items() if isinstance(h, dict) and h.get("say")]
        idea_id = upsert_idea(db, report, f"script:{row['id']}", title, content_type="reel", hooks=hooks,
                              origin="reel" if row["reference_id"] else "manual",
                              ref_id=row["reference_id"], pitch=_first_line(" ".join(
                                  ln.get("say", "") for ln in draft.get("lines", [])[:2])))
        if row["reference_id"]:
            if ideas_store.link_reel(db, idea_id, ref_id=row["reference_id"]):
                report.updated["links"] += 1
        db.conn.execute("UPDATE scripts SET idea_id=? WHERE id=?", (idea_id, row["id"]))
        db.conn.commit()
        report.updated["scripts_linked"] += 1
        _refresh(db, report, idea_id)


# ── f. discover ideas ──

def backfill_discover(db: WMVDB, report: Report) -> None:
    rows = db.conn.execute("SELECT id FROM nodes WHERE type='idea' AND source_file=? ORDER BY created_at, id",
                           (ideas_store.IDEA_SOURCE,)).fetchall()
    for row in rows:
        before = ideas_store.to_public(db.get_node(row["id"]))
        if before["number"] is None:
            ideas_store.init_discovered(db, row["id"], commit=True)
            report.updated["discover_numbered"] += 1
        _refresh(db, report, row["id"])


# ── g. hook scores ──

def backfill_hook_scores(db: WMVDB, opts: Options, report: Report) -> None:
    if not opts.page.is_file():
        report.notes.append(f"hook-score page not found: {opts.page}")
        return
    counts = hook_scores.import_blob(db, opts.page)
    report.created["hook_scores"] += counts["imported"]
    report.updated["hook_scores"] += counts["updated"]


def backfill_missing_scores(db: WMVDB, report: Report) -> None:
    """Score the idea hooks and carousel covers that have no row (our own scorer); old rows stay as they are."""
    report.created["hook_scores_rescored"] += hook_scores.rescore_missing(db)


# ── h. recovered scripts ──

def backfill_recovered(db: WMVDB, opts: Options, report: Report) -> None:
    """Add the real script of each finished video (after ideas, scripts and outputs exist). One report line each."""
    for outcome in recovered.import_all(db, opts.recovered_dir):
        report.recovered.append(outcome.line())
        if outcome.changed:
            report.updated["recovered"] += 1


# ── run ──

def run(db: WMVDB, opts: Options) -> tuple[Report, dict]:
    config.WMV_LIBRARY_DIR = opts.library_dir
    carousel_studio.clear_caches()
    store.ensure_schema(db)
    report = Report()
    backfill_video_concepts(db, opts, report)
    carousel_info = backfill_carousels(db, opts, report)
    backfill_data_hooks(db, opts, report)
    backfill_orphan_scripts(db, report)
    backfill_discover(db, report)
    backfill_piece_numbers(db, opts, report)
    backfill_recovered(db, opts, report)
    backfill_hook_scores(db, opts, report)
    backfill_missing_scores(db, report)
    return report, carousel_info


def summary(db: WMVDB) -> dict:
    ideas = ideas_store.list_ideas(db, limit=10_000)
    outputs = ideas_store.list_outputs(db)
    return {"ideas": len(ideas),
            "ideas_by_origin": dict(Counter(i["origin"] for i in ideas)),
            "ideas_by_stage": dict(Counter(i["stage"] for i in ideas)),
            "ideas_by_type": dict(Counter(i["content_type"] for i in ideas)),
            "outputs_by_kind": dict(Counter(o["kind"] for o in outputs)),
            "hook_scores": hook_scores.count(db),
            "coverage": coverage.check(db)["counts"]}


def _copy_db(src: Path, dest: Path) -> None:
    if not src.is_file():
        return
    source, target = sqlite3.connect(str(src)), sqlite3.connect(str(dest))
    with target:
        source.backup(target)
    source.close()
    target.close()


def execute(opts: Options, dry_run: bool) -> dict:
    """Run the backfill (on a throwaway copy of the DB when dry_run) and return the report as a dict."""
    tmp = Path(tempfile.mkdtemp(prefix="wmv-backfill-")) if dry_run else None
    path = opts.db_path
    if tmp is not None:
        path = tmp / "copy.sqlite"
        _copy_db(opts.db_path, path)
    db = WMVDB(path)
    try:
        db.migrate()
        report, carousels = run(db, opts)
        return {"created": dict(report.created), "updated": dict(report.updated), "notes": report.notes,
                "recovered": report.recovered, "created_total": report.total(report.created), "updated_total": report.total(report.updated),
                "carousels": carousels, "after": summary(db), "dry_run": dry_run}
    finally:
        db.close()
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)


def _options(args: argparse.Namespace) -> Options:
    library_dir = Path(args.library_dir).expanduser() if args.library_dir else config.WMV_LIBRARY_DIR
    specs = [library_dir / carousel_studio.SPECS_DIRNAME]
    if args.specs_dir:
        specs.append(Path(args.specs_dir).expanduser())
    opts = Options(db_path=Path(args.db).expanduser() if args.db else config.WMV_DB_PATH,
                   library_dir=library_dir, specs_dirs=specs)
    for name in ("series_map", "catalog", "hook_bank", "page", "recovered_dir"):
        if getattr(args, name):
            setattr(opts, name, Path(getattr(args, name)).expanduser())
    return opts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="count what would change; write nothing")
    for name in ("db", "library-dir", "specs-dir", "series-map", "catalog", "hook-bank", "page", "recovered-dir"):
        parser.add_argument(f"--{name}")
    args = parser.parse_args(argv)
    result = execute(_options(args), args.dry_run)
    print(json.dumps({k: v for k, v in result.items() if k not in ("created_total", "updated_total", "recovered")}, indent=1))
    print("recovered scripts:")
    for line in result["recovered"]:
        print("  " + line)
    print(f"{result['created_total']} created, {result['updated_total']} updated"
          + (" (dry run, nothing written)" if result["dry_run"] else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
