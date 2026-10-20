"""Shared fixtures for the idea-discovery tests: a small synthetic mind map (no real files needed)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from reels_kg.wmv import config
from reels_kg.wmv.db import WMVDB
from reels_kg.wmv.ingest_md import canonicalize_emotions


@dataclass
class MiniGraph:
    db: WMVDB
    ids: dict[str, int] = field(default_factory=dict)

    def __getitem__(self, key: str) -> int:
        return self.ids[key]


def build_mini_graph(db: WMVDB) -> MiniGraph:
    g = MiniGraph(db)
    add = lambda key, *a, **k: g.ids.__setitem__(key, db.upsert_node(*a, **k))  # noqa: E731
    add("P1", "pillar", "Loss Aversion", status="active")
    add("P2", "pillar", "Social Proof", status="active")
    add("A1", "angle", "A1 · They Sell Tickets", status="active", meta={"code": "A1", "subtitle": "free nights"})
    add("A2", "angle", "A2 · Built for Your Taste", status="active", meta={"code": "A2"})
    add("A3", "angle", "A3 · The Loneliness Cure", status="active", meta={"code": "A3"})
    add("A4", "angle", "A4 · Tonight Is Allowed", status="active", meta={"code": "A4"})
    add("AK", "angle", "A0 · Killed angle", status="killed", meta={"code": "A0"})
    add("larry", "persona", "Last-to-Know Larry", status="active", body="always hears about it on Monday")
    add("lina", "persona", "Lonely Lina", status="active")
    add("priya", "persona", "Analysis Paralysis Priya", status="active")
    add("zara", "persona", "Scrolling Zombie Zara", status="active")
    add("dead", "persona", "Archived Arnold", status="killed")
    for name in ("Relief", "Belonging", "Curiosity", "FOMO", "Identity", "Anxiety", "Humour"):
        add(name, "emotion", name, status="active")
    add("fmt_ab", "format", "This-or-that", status="active")
    add("fmt_split", "format", "split screen", status="active")
    add("fmt_tweet", "format", "tweet", status="active")
    add("fmt_ai", "format", "ai animation ad", status="active")
    add("structure", "structure", "problem setter + rapid solution + benefit + call to action", status="active")
    add("reel", "reel", "Some reel (abc)", status="active")
    add("script", "script", "Where did the plan go?", body="You saw the plan at six. Gone by eight.",
        status="produced")
    add("hook_pick", "hook", "Why does every plan die at 'idk, you pick'?", status="saved")
    add("hook_rej", "hook", "Stop scrolling", status="rejected")
    e = db.upsert_edge
    e(g["A1"], g["larry"], "targets_persona")
    e(g["A2"], g["P1"], "uses_psychology")
    e(g["P1"], g["lina"], "targets_persona")
    e(g["P1"], g["Relief"], "evokes_emotion")
    e(g["larry"], g["Belonging"], "evokes_emotion")
    e(g["A3"], g["lina"], "targets_persona")
    e(g["fmt_ab"], g["A1"], "derived_from")
    e(g["reel"], g["structure"], "exemplifies")
    e(g["reel"], g["fmt_split"], "exemplifies")
    e(g["hook_pick"], g["script"], "derived_from")
    e(g["script"], g["larry"], "targets_persona")
    e(g["script"], g["Belonging"], "evokes_emotion")
    e(g["hook_pick"], g["A1"], "exemplifies")
    e(g["hook_rej"], g["A4"], "exemplifies")
    e(g["hook_rej"], g["zara"], "targets_persona")
    db.add_feedback(g["hook_pick"], "picked", "client_pick", source="seed")
    db.add_feedback(g["hook_rej"], "rejected", "client_reject", source="seed")
    canonicalize_emotions(db)
    return g


@pytest.fixture
def no_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Point the brand/format/live-hook sources at an empty dir so the built-in fallbacks are used."""
    empty = tmp_path / "no-sources"
    empty.mkdir()
    monkeypatch.setattr(config, "SKILLS_ROOT", empty)
    monkeypatch.setattr(config, "HYPERFRAMES_ROOT", empty)
    monkeypatch.setattr(config, "MOCK_PROVIDERS", False)
    return empty


@pytest.fixture
def mini(db: WMVDB, no_sources) -> MiniGraph:
    return build_mini_graph(db)
