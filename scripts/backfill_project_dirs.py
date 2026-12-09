#!/usr/bin/env python3
"""Record the project folder of existing videos on the site, so they open in the editor (run on the Mac).

  python3 scripts/backfill_project_dirs.py            show what would be recorded; change nothing
  python3 scripts/backfill_project_dirs.py --write    record it (PUT /api/pieces/{id}/project)

Matches wmv-hyperframes/videos/recreate/I-<number>-<slug>/ to the newest video piece of idea <number> (the folder only
holds the newest state), when that piece has no folder yet. Pieces whose script was recovered already know their folder.
Reads WMV_CONTENT_URL and WMV_API_TOKEN like the other workers; the token is never printed.
"""
from __future__ import annotations

import argparse
import importlib.util
import re
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("wmv_editor", Path(__file__).with_name("wmv_editor.py"))
editor = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(editor)

FOLDER_RE = re.compile(r"^I-(\d+)-")


def local_projects() -> dict[int, str]:
    """{idea number: 'videos/recreate/I-157-coil'} for every recreation folder that holds a project."""
    out: dict[int, str] = {}
    for folder in sorted((editor.ROOT / "videos" / "recreate").glob("I-*")):
        found = FOLDER_RE.match(folder.name)
        if found and (folder / "index.html").is_file():
            out[int(found.group(1))] = f"videos/recreate/{folder.name}"
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--write", action="store_true", help="record the folders (default: only show them)")
    args = parser.parse_args(argv)
    projects = local_projects()
    ideas = editor.site("GET", "ideas?view=v2&limit=1000")
    rows = ideas if isinstance(ideas, list) else next((v for v in ideas.values() if isinstance(v, list)), [])
    by_number = {i.get("number"): i for i in rows if isinstance(i, dict)}
    changed = 0
    for number, folder in projects.items():
        idea = by_number.get(number)
        if idea is None:
            print(f"I-{number}: no such idea on the site ({folder})")
            continue
        detail = editor.site("GET", f"ideas/{idea['id']}")
        pieces = [o for o in detail.get("outputs") or [] if o.get("kind") == "video" and not o.get("replaced_by")]
        # The folder holds the newest state only, so only the newest piece renders from it (a silent variant is not it).
        full = [o for o in pieces if "NO-MUSIC" not in str(o.get("key"))] or pieces
        newest = max(full, key=lambda o: o.get("seq") or 0, default=None)
        todo = [o for o in pieces if o is newest and not o.get("project_dir")]
        if not todo:
            print(f"I-{number}: nothing to do ({len(pieces)} video piece(s) already know their folder)")
        for piece in todo:
            print(f"I-{number} piece {piece.get('code')} ({piece.get('key')}) -> {folder}{'' if args.write else '  [not written]'}")
            if args.write:
                editor.site_json("PUT", f"pieces/{piece['id']}/project", {"project_dir": folder})
            changed += 1
    print(f"{changed} piece(s) {'recorded' if args.write else 'would be recorded; run with --write'}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except editor.EditorError as e:
        print(f"failed: {e}", file=sys.stderr)
        raise SystemExit(1) from e
