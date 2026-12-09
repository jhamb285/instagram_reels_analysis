"""Embed hook scores (and alternative hooks) into the Library page.

Usage: python3 scripts/build_hook_scores.py <scores.json> [<options.json>] [<carousel_scores.json>]
       python3 scripts/build_hook_scores.py <scores.json> [<options.json>] --carousel <carousel_scores.json>

Reads the scorer output (a list of {hook, score, verdict, weakest, checks, flags}) and, when given,
the alternatives file (a list of {hook, fix, options}), and writes them as one JSON object keyed by
the normalised hook line into the HOOK-SCORES block of src/reels_kg/wmv/static/library.html.
The page looks a card's line up with the same normalisation (hsKey in library.html).

The optional carousel file has the same shape as the scores file and holds the scores of carousel
cover hooks (the `cover` line of each hook in meta.json). Those are embedded alongside, marked
"carousel": true, and never overwrite a video hook with the same line. Pass "-" as <options.json>
to give carousel scores positionally without an options file.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

PAGE = Path(__file__).resolve().parents[1] / "src/reels_kg/wmv/static/library.html"
BLOCK = re.compile(r"(<!-- HOOK-SCORES:START -->).*?(<!-- HOOK-SCORES:END -->)", re.S)


def key(line: str) -> str:
    text = line.strip().strip("“”\"").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return text.strip().lower()


def _entry(row: dict, extra: dict) -> dict:
    return {
        "score": row["score"], "verdict": row["verdict"], "weakest": row["weakest"],
        "checks": row["checks"], "flags": row.get("flags", []),
        "fix": extra.get("fix", ""),
        "options": [{"hook": o["hook"], "score": o["score"], "why": o.get("why", "")} for o in extra.get("options", [])],
    }


def main(scores_path: str, options_path: str | None = None, carousel_path: str | None = None) -> None:
    scores = json.loads(Path(scores_path).read_text(encoding="utf-8"))
    options = json.loads(Path(options_path).read_text(encoding="utf-8")) if options_path and options_path != "-" else []
    fixes = {key(entry["hook"]): entry for entry in options}
    data = {}
    for row in scores:
        data[key(row["hook"])] = _entry(row, fixes.get(key(row["hook"]), {}))
    carousel_count = 0
    if carousel_path:
        for row in json.loads(Path(carousel_path).read_text(encoding="utf-8")):
            if key(row["hook"]) not in data:
                data[key(row["hook"])] = _entry(row, {}) | {"carousel": True}
                carousel_count += 1
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = PAGE.read_text(encoding="utf-8")
    if not BLOCK.search(html):
        raise SystemExit("HOOK-SCORES block not found in library.html")
    html = BLOCK.sub(lambda m: f'{m.group(1)}<script type="application/json" id="hook-scores">{payload}</script>{m.group(2)}', html)
    PAGE.write_text(html, encoding="utf-8")
    with_options = sum(1 for value in data.values() if value["options"])
    print(f"embedded {len(data)} hooks, {with_options} with options, {carousel_count} carousel cover hooks")


def _args(argv: list[str]) -> tuple[str, str | None, str | None]:
    carousel = None
    if "--carousel" in argv:
        at = argv.index("--carousel")
        if at + 1 >= len(argv):
            raise SystemExit("--carousel needs a file")
        carousel = argv[at + 1]
        argv = argv[:at] + argv[at + 2:]
    if not argv or len(argv) > 3 or (carousel and len(argv) > 2):
        raise SystemExit(__doc__)
    return argv[0], argv[1] if len(argv) > 1 else None, carousel or (argv[2] if len(argv) > 2 else None)


if __name__ == "__main__":
    main(*_args(sys.argv[1:]))
