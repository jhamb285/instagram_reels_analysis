"""Propose watchlist handles from creators of reels already saved (refs.creator in the WMV DB).

The brain DB `reels` table stores no creator handle (only a slug, URL and analysis), so refs.creator, filled by profile
ingest and the blueprint download, is the only source. Run: python -m reels_kg.wmv.viral_seed [--apply]
"""
from __future__ import annotations

import argparse

from . import config, store
from .db import WMVDB
from .viral import HandleError, normalize_handle


def propose_handles(db: WMVDB, limit: int = 15, skip_watchlisted: bool = True) -> list[dict]:
    """[{handle, reels, views}] for creators with saved reels, most reels first."""
    store.ensure_schema(db)
    rows = db.conn.execute("SELECT creator, COUNT(*) AS n, COALESCE(SUM(views), 0) AS v FROM refs "
                           "WHERE creator IS NOT NULL AND creator != '' GROUP BY creator").fetchall()
    have = {r["handle"] for r in db.conn.execute("SELECT handle FROM viral_watchlist")} if skip_watchlisted else set()
    merged: dict[str, dict] = {}
    for row in rows:
        try:
            handle = normalize_handle(row["creator"])
        except HandleError:
            continue
        if handle not in have:
            entry = merged.setdefault(handle, {"handle": handle, "reels": 0, "views": 0})
            entry["reels"] += row["n"]
            entry["views"] += row["v"]
    return sorted(merged.values(), key=lambda e: (-e["reels"], -e["views"], e["handle"]))[:max(0, limit)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Propose viral-finder watchlist handles from saved reels")
    parser.add_argument("--limit", type=int, default=15)
    parser.add_argument("--apply", action="store_true", help="add the proposals to the watchlist (default: dry run)")
    parser.add_argument("--dry-run", action="store_true", help="print only (the default)")
    args = parser.parse_args(argv)
    from . import viral_store

    db = WMVDB(config.WMV_DB_PATH)
    try:
        found = propose_handles(db, args.limit)
        for e in found:
            print(f"@{e['handle']}\t{e['reels']} reels\t{e['views']} views")
        if not found:
            print("No creator handles are stored on saved reels yet.")
        elif args.apply and not args.dry_run:
            added, _ = viral_store.add_handles(db, [e["handle"] for e in found])
            print(f"Added {len(added)} to the watchlist.")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
