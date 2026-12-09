"""Content pieces numbered under their idea (17.2): migration, new rows, carousel cities, legacy codes."""
from __future__ import annotations

import json

from reels_kg.wmv import ideas_store
from reels_kg.wmv.db import WMVDB

from .test_backfill_ideas import _db, backfill, world  # noqa: F401


def _pieces(db: WMVDB) -> dict[str, dict]:
    return {o["key"]: o for o in ideas_store.list_outputs(db)}


def _snapshot(db: WMVDB) -> list[tuple]:
    return [tuple(r) for r in db.conn.execute(
        "SELECT id, idea_id, key, city, design, seq, cut, hook_id, state FROM idea_outputs ORDER BY id")]


def test_should_number_the_hook_a_video_second_under_its_idea(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)

    pieces = _pieces(db)

    number = pieces["one.mp4"]["idea_number"]
    assert (pieces["one.mp4"]["code"], pieces["two.mp4"]["code"]) == (f"{number}.1", f"{number}.2")
    assert (pieces["two.mp4"]["cut"], pieces["two.mp4"]["hook_id"]) == ("hook", "A")
    assert pieces["two.mp4"]["legacy_code"] == "V-02"
    assert pieces["three.mp4"]["code"].endswith(".1")  # each idea counts from 1
    db.close()


def test_should_leave_every_number_alone_when_the_migration_runs_again(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)
    before = _snapshot(db)

    assert ideas_store.assign_piece_seqs(db) == 0
    backfill.execute(world, dry_run=False)

    assert _snapshot(_db(world)) == before
    db.close()


def test_should_number_pieces_that_have_no_seq_in_catalogue_order_and_keep_numbered_ones(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)
    before = _snapshot(db)
    db.conn.execute("UPDATE idea_outputs SET seq=NULL, cut=NULL, hook_id=NULL")
    db.conn.execute("DELETE FROM wmv_meta WHERE key LIKE 'piece_seq_%'")  # a database from before numbering has no counters
    db.conn.commit()

    assert ideas_store.assign_piece_seqs(db, json.loads(world.catalog.read_text())) == 5  # three videos and two carousel cities
    assert _snapshot(db) == before
    db.close()


def test_should_give_one_seq_per_carousel_city_whatever_the_design_count(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)
    db.conn.execute("UPDATE idea_outputs SET design='other' WHERE kind='carousel' AND city='dubai'")
    ideas_store.add_output(db, db.conn.execute("SELECT idea_id FROM idea_outputs WHERE kind='carousel' LIMIT 1").fetchone()[0],
                           "carousel", next(o["key"] for o in ideas_store.list_outputs(db) if o["kind"] == "carousel"),
                           "dubai", "third-design")

    rows = db.conn.execute("SELECT city, COUNT(*) AS n, COUNT(DISTINCT seq) AS seqs FROM idea_outputs "
                           "WHERE kind='carousel' GROUP BY city").fetchall()

    assert {r["city"]: r["seqs"] for r in rows} == {"dubai": 1, "bangalore": 1}
    assert next(r["n"] for r in rows if r["city"] == "dubai") >= 2
    db.close()


def test_should_give_a_new_video_the_next_seq_and_never_reuse_one(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)
    idea_id = _pieces(db)["one.mp4"]["idea_id"]

    made = ideas_store.add_output(db, idea_id, "video", "new_cut.mp4", cut="test")
    again = ideas_store.add_output(db, idea_id, "video", "new_cut.mp4", cut="test")

    assert (made["seq"], again["seq"]) == (3, 3)
    assert (made["cut"], made["state"]) == ("test", "made")
    db.conn.execute("DELETE FROM idea_outputs WHERE id=?", (made["id"],))
    assert ideas_store.add_output(db, idea_id, "video", "newer.mp4")["seq"] == 4
    db.close()


def test_should_keep_the_legacy_code_beside_the_new_one_for_links(backfill, world) -> None:
    backfill.execute(world, dry_run=False)
    db = _db(world)
    idea_id = _pieces(db)["two.mp4"]["idea_id"]

    outs = ideas_store.node_outputs(db, idea_id)
    links = ideas_store.page_links(db, idea_id)

    assert [(o["code"], o["legacy_code"]) for o in outs if o["key"] == "two.mp4"][0][1] == "V-02"
    assert links["library"] == f"library#{outs[0]['code']}"
    assert ideas_store.legacy_code("carousel", 3) == "C-03" and ideas_store.piece_code(17, 2) == "17.2"
    assert ideas_store.piece_code(None, 2) == ""
    db.close()
