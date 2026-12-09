"""Idea discovery (P4): gap search over mind-map tuples, scoring, MMR, generation and feedback.

A tuple is angle(active) x persona(active) x emotion(canonical) x format, plus an optional
structure (from reels/refs) and an optional live hook (data token or series concept).

    score = w_novelty * novelty          1 - max similarity to existing scripts/ideas (pluggable; token-shingle Jaccard)
          + w_coherence * coherence      graph support between members (direct edges, shared pillars, co-occurring hooks)
          + w_prior * emotion_prior      MASTER_ANGLES emotion weights (Relief 30 ... Identity 10), scaled to 0..1
          + w_feedback * feedback        tanh(sum of feature log-odds / 2) in -1..1, learned from saves/picks vs rejects

The pool is sampled with a deterministic seed, ranked, and the top N are picked with MMR
so they don't all share one angle. Each pick gets one LLM call (title, pitch, hooks A/B/C,
format) and becomes an `idea` node (status new) with `derived_from` edges to every member.
"""
from __future__ import annotations

import itertools
import json
import math
import random
import re
import time
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Protocol

from . import config, ideas_store
from .db import WMVDB
from .ideas_prompt import (
    IDEA_SYSTEM, BrandContext, IdeaParseError, MockIdeaClient, TupleText, brand_flags, build_idea_prompt,
    build_transfer_prompt, idea_text, load_brand_rules, parse_idea, parse_variants,
)
from .taxonomy import STORY_SHAPE

SLOTS = ("angle", "persona", "emotion", "format", "structure", "live_hook")
REQUIRED_SLOTS = ("angle", "persona", "emotion", "format")
REASON_TAGS = ("too generic", "off-brand", "wrong persona", "not funny", "seen it", "other")
# A reject only counts against the slots the reason is about; other reasons count against every slot.
REASON_SLOTS: dict[str, tuple[str, ...]] = {"wrong persona": ("persona",)}
POSITIVE_ACTIONS = ("picked", "saved")
NEGATIVE_ACTIONS = ("rejected",)
# Not short vertical WMV video (or off-brand, e.g. anything "AI").
# The wmv-hooks skill also rules out talking heads, podcasts and reactions for a faceless brand.
FORMAT_EXCLUDE = {"tweet", "essay", "mp4 video", "long (60s+)", "viral video", "talking head", "podcast",
                  "reaction", "3-daily automated video engine + daily-carousel tooling"}
_FORMAT_EXCLUDE_RE = re.compile(r"\bai\b", re.I)
FALLBACK_FORMATS = {
    "This-or-that": "split screen of two real venue posters; gold flood wipes to the pick; 'comment A or B'",
    "Myth-or-fact": "MYTH ghost slab, FACT stamp slams with a live count",
    "Rating": "'rate your Friday' meter fills to a score",
    "Guess-and-reveal": "counter climbs to a live number, then the personal question",
    "Problem vs solution": "chaos (UI pile-up) hard-cuts to one clean map",
}
# Reel-derived structure kinds that describe a whole video (single-word pacing/CTA tags are too thin).
# Structures without an entity_type (e.g. P2 blueprints) always qualify.
STRUCTURE_KINDS = {"content_formula", "narrative_arc"}  # nodes imported before taxonomy groups
DEFAULT_PRIOR = 0.05
SMOOTHING = 2.0
OPTIONAL_SLOT_RATE = 0.3
POOL_SIZE = 1500
IDEA_SOURCE = "wmv:ideas"
LIVE_HOOK_SOURCE = "hyperframes:videos/_series/ROUND3_CONCEPTS.md"
MAX_IDEAS = 10


@dataclass(frozen=True)
class ScoreWeights:
    novelty: float = 0.35
    coherence: float = 0.30
    prior: float = 0.15
    feedback: float = 0.20


DEFAULT_WEIGHTS = ScoreWeights()


# ── Similarity (pluggable) ──

class Similarity(Protocol):
    def fit(self, corpus: list[str]) -> None: ...

    def max_similarity(self, text: str) -> float: ...


_STOP = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "it", "you", "your", "at", "with",
         "not", "this", "that", "be", "are", "but", "by", "from", "as", "its", "it's", "we", "our"}


def shingles(text: str) -> set[str]:
    """Unigrams + bigrams of lower-cased content words."""
    tokens = [t for t in re.findall(r"[a-z0-9']+", (text or "").lower()) if t not in _STOP]
    return set(tokens) | {f"{a} {b}" for a, b in zip(tokens, tokens[1:])}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class JaccardSimilarity:
    """Default similarity: token-shingle Jaccard. No embedding API needed."""

    def __init__(self) -> None:
        self._docs: list[set[str]] = []

    def fit(self, corpus: list[str]) -> None:
        self._docs = [s for s in (shingles(t) for t in corpus) if s]

    def max_similarity(self, text: str) -> float:
        sh = shingles(text)
        return max((jaccard(sh, d) for d in self._docs), default=0.0)


# ── Graph snapshot ──

@dataclass
class Snapshot:
    nodes: dict[int, dict]
    out: dict[int, set[tuple[int, str]]]
    inc: dict[int, set[tuple[int, str]]]

    @classmethod
    def load(cls, db: WMVDB) -> "Snapshot":
        nodes = {}
        for r in db.conn.execute("SELECT id, type, title, body, status, meta_json, created_at FROM nodes"):
            node = dict(r)
            node["meta"] = json.loads(node.pop("meta_json") or "{}")
            nodes[node["id"]] = node
        out: dict[int, set[tuple[int, str]]] = defaultdict(set)
        inc: dict[int, set[tuple[int, str]]] = defaultdict(set)
        for e in db.conn.execute("SELECT src, dst, type FROM edges"):
            out[e["src"]].add((e["dst"], e["type"]))
            inc[e["dst"]].add((e["src"], e["type"]))
        return cls(nodes, out, inc)

    def neighbours(self, node_id: int, node_type: str | None = None) -> set[int]:
        ids = {n for n, _ in self.out.get(node_id, ())} | {n for n, _ in self.inc.get(node_id, ())}
        if node_type:
            ids = {n for n in ids if self.nodes.get(n, {}).get("type") == node_type}
        return ids

    def linked(self, a: int, b: int) -> bool:
        return b in self.neighbours(a)

    def of_type(self, node_type: str) -> list[dict]:
        return [n for n in self.nodes.values() if n["type"] == node_type]

    def title(self, node_id: int | None) -> str:
        return self.nodes[node_id]["title"] if node_id in self.nodes else ""


# ── Tuples and candidates ──

@dataclass(frozen=True)
class IdeaTuple:
    angle: int
    persona: int
    emotion: int
    format: int
    structure: int | None = None
    live_hook: int | None = None

    def members(self) -> dict[str, int]:
        return {slot: getattr(self, slot) for slot in SLOTS if getattr(self, slot) is not None}

    def features(self) -> list[str]:
        return [f"{slot}:{node_id}" for slot, node_id in self.members().items()]

    def core(self) -> tuple[int, int, int, int]:
        return (self.angle, self.persona, self.emotion, self.format)


@dataclass
class Candidate:
    tuple: IdeaTuple
    novelty: float = 0.0
    coherence: float = 0.0
    prior: float = 0.0
    feedback: float = 0.0
    total: float = 0.0
    weights: ScoreWeights = field(default_factory=ScoreWeights)

    def breakdown(self) -> dict:
        return {"total": round(self.total, 4), "novelty": round(self.novelty, 4),
                "coherence": round(self.coherence, 4), "prior": round(self.prior, 4),
                "feedback": round(self.feedback, 4), "weights": asdict(self.weights)}


@dataclass
class Filters:
    angle_id: int | None = None
    persona_id: int | None = None
    emotion_id: int | None = None
    format_id: int | None = None
    structure_id: int | None = None
    live_hook_id: int | None = None
    focus_id: int | None = None

    def fixed(self) -> dict[str, int]:
        pairs = {"angle": self.angle_id, "persona": self.persona_id, "emotion": self.emotion_id,
                 "format": self.format_id, "structure": self.structure_id, "live_hook": self.live_hook_id}
        return {k: v for k, v in pairs.items() if v is not None}


class DiscoveryError(ValueError):
    """Bad discover request (unknown node, wrong type, nothing to search)."""


# ── Live hooks (data tokens + series concepts) ──

LIVE_TOKENS = {
    "{{city_venues_scanned}}": "Live count of venues WMV reads in the city every day",
    "{{city_weekend_events}}": "Live count of things on in the city this weekend",
    "{{city_venues_live}}": "Live count of venues that posted plans today",
    "{{sunday_events}}": "Live count of things on this Sunday",
    "{{city_monday_posted}}": "Live count of venues that posted on Monday",
    "{{stories_last_run}}": "Live count of stories read in the last run",
}
FALLBACK_SERIES = {
    "This or that: pick your night (weekly series)":
        "Weekly: one category per beat, 3 real options this week labelled A/B/C; 'Comment A, B or C. Then go.'",
    "Myth or fact: [city] is dead on [day] (daily series)":
        "Daily: myth stamps, then FACT: the live count for that day, the real events, '[Day] is allowed.'",
}


def seed_formats(db: WMVDB, skills_root: Path | None = None) -> list[int]:
    """Upsert the faceless interactive formats from the wmv-hooks skill as format nodes. Idempotent."""
    formats = dict(FALLBACK_FORMATS)
    skill = Path(skills_root or config.SKILLS_ROOT) / "wmv-hooks/SKILL.md"
    if skill.exists():
        text = skill.read_text(encoding="utf-8")
        block = text.split("Interactive formats that fit a faceless brand", 1)[-1].split("Not for WMV", 1)[0]
        found = {m.group(1).strip(): m.group(2).strip()
                 for m in re.finditer(r"^- ([^→\n]+?) → (.+)$", block, re.M)} if block != text else {}
        if found:
            formats = found
    return [db.upsert_node("format", title, body=body, status="active", source_file="skills:wmv-hooks/SKILL.md",
                           source_anchor="#2-hook-system", meta={"kind": "interactive", "wmv": True}, commit=False)
            for title, body in formats.items()]


def seed_live_hooks(db: WMVDB, hyperframes_root: Path | None = None) -> list[int]:
    """Upsert live_hook nodes: data tokens found in the scripts plus the saved series concepts. Idempotent."""
    root = Path(hyperframes_root or config.HYPERFRAMES_ROOT)
    tokens = dict(LIVE_TOKENS)
    for rel in ("videos/WMV_ALL_SCRIPTS.md", "videos/_series/vo-scripts.json"):
        path = root / rel
        if path.exists():
            for token in set(re.findall(r"\{\{(?:city_|sunday_|stories_)[a-z_]+\}\}", path.read_text(encoding="utf-8"))):
                tokens.setdefault(token, "Live data token used in produced scripts")
    series = dict(FALLBACK_SERIES)
    concepts = root / "videos/_series/ROUND3_CONCEPTS.md"
    if concepts.exists():
        text = concepts.read_text(encoding="utf-8")
        found = {}
        for m in re.finditer(r"^### ✅ SAVED · (?:Concept \w+(?:, reworked)?: )?\"?(.+?)\"?\s*\((.+?)\)\s*$", text, re.M):
            found[f"{m.group(1).strip()} ({m.group(2).strip()})"] = "Saved series concept (ROUND3_CONCEPTS.md)"
        if found:
            series = found
    ids = []
    for token, body in sorted(tokens.items()):
        ids.append(db.upsert_node("live_hook", token, body=body, status="active", source_file=LIVE_HOOK_SOURCE,
                                  source_anchor="#tokens", meta={"kind": "token"}, commit=False))
    for title, body in series.items():
        ids.append(db.upsert_node("live_hook", title, body=body, status="active", source_file=LIVE_HOOK_SOURCE,
                                  source_anchor="#arpits-decisions-2026-10-14", meta={"kind": "series"}, commit=False))
    db.conn.commit()
    return ids


# ── Slot pools ──

def _is_story_shape(meta: dict) -> bool:
    """Taxonomy groups carry a kind (only story shapes are structures for ideas); older nodes an entity_type."""
    if "kind" in meta:
        return meta["kind"] == STORY_SHAPE
    return meta.get("entity_type", "content_formula") in STRUCTURE_KINDS


def slot_pools(snap: Snapshot) -> dict[str, list[int]]:
    def active(node_type: str) -> list[int]:
        return sorted(n["id"] for n in snap.of_type(node_type) if n["status"] == "active")

    emotions = [n["id"] for n in snap.of_type("emotion") if n["meta"].get("canonical")]
    formats = [i for i in active("format") if snap.title(i).strip().lower() not in FORMAT_EXCLUDE
               and not _FORMAT_EXCLUDE_RE.search(snap.title(i)) and snap.nodes[i]["meta"].get("for_ideas", True)]
    return {"angle": active("angle"), "persona": active("persona"),
            "emotion": sorted(emotions) or active("emotion"), "format": formats,
            "structure": [i for i in active("structure") if _is_story_shape(snap.nodes[i]["meta"])],
            "live_hook": active("live_hook")}


def resolve_emotion(db: WMVDB, emotion: str | int | None) -> int | None:
    if emotion is None or emotion == "":
        return None
    if isinstance(emotion, int) or str(emotion).isdigit():
        return int(emotion)
    from .ingest_md import canonical_emotion
    row = db.find_node("emotion", canonical_emotion(str(emotion)))
    if row is None:
        raise DiscoveryError(f"Unknown emotion {emotion!r}")
    return int(row["id"])


def _check_filters(snap: Snapshot, filters: Filters) -> None:
    for slot, node_id in filters.fixed().items():
        node = snap.nodes.get(node_id)
        if node is None or node["type"] != slot:
            raise DiscoveryError(f"{slot}_id={node_id} is not a {slot} node")
    if filters.focus_id is not None and filters.focus_id not in snap.nodes:
        raise DiscoveryError(f"focus_id={filters.focus_id} not found")


def constrained_pools(snap: Snapshot, filters: Filters) -> dict[str, list[int]]:
    _check_filters(snap, filters)
    pools = slot_pools(snap)
    fixed = filters.fixed()
    if filters.focus_id is not None:
        focus = snap.nodes[filters.focus_id]
        if focus["type"] in SLOTS:
            fixed.setdefault(focus["type"], focus["id"])
        else:
            near = snap.neighbours(focus["id"])
            near |= {n2 for n1 in near for n2 in snap.neighbours(n1)}
            for slot in ("angle", "persona", "emotion"):
                narrowed = [i for i in pools[slot] if i in near]
                if narrowed:
                    pools[slot] = narrowed
    for slot, node_id in fixed.items():
        pools[slot] = [node_id]
    missing = [s for s in REQUIRED_SLOTS if not pools[s]]
    if missing:
        raise DiscoveryError(f"Nothing to search: no active {', '.join(missing)} nodes. Run `reels-kg wmv ingest`.")
    return pools


def sample_pool(pools: dict[str, list[int]], rng: random.Random, size: int = POOL_SIZE,
                force_structure: bool = False, force_live_hook: bool = False) -> list[IdeaTuple]:
    """Deterministic candidate pool: every core combo if it fits, else `size` seeded random draws."""
    core = [pools[s] for s in REQUIRED_SLOTS]
    total = math.prod(len(p) for p in core)
    if total <= size:
        combos: Iterable[tuple[int, ...]] = itertools.product(*core)
    else:
        seen: set[tuple[int, ...]] = set()
        for _ in range(size * 4):
            seen.add(tuple(rng.choice(p) for p in core))
            if len(seen) >= size:
                break
        combos = sorted(seen)

    def optional(slot: str, force: bool) -> int | None:
        if not pools[slot]:
            return None
        if force or rng.random() < OPTIONAL_SLOT_RATE:
            return rng.choice(pools[slot])
        return None

    return [IdeaTuple(*combo, structure=optional("structure", force_structure),  # type: ignore[misc]
                      live_hook=optional("live_hook", force_live_hook)) for combo in combos]


# ── Coherence ──

def _pillars(snap: Snapshot, node_id: int) -> set[int]:
    return snap.neighbours(node_id, "pillar")


def pair_support(snap: Snapshot, a: int, b: int) -> float:
    """1.0 for a direct edge, 0.6 for a shared pillar, 0.5 for a shared hook/reel/script, else 0."""
    if snap.linked(a, b):
        return 1.0
    if _pillars(snap, a) & _pillars(snap, b):
        return 0.6
    bridges = {"hook", "reel", "script", "story_thread"}
    shared = snap.neighbours(a) & snap.neighbours(b)
    if any(snap.nodes[n]["type"] in bridges for n in shared if n in snap.nodes):
        return 0.5
    return 0.0


def _text_support(snap: Snapshot, a: int, b: int) -> float:
    def doc(i: int) -> str:
        n = snap.nodes[i]
        return f"{n['title']} {n['body']} {n['meta'].get('subtitle', '')}"
    return min(1.0, 4 * jaccard(shingles(doc(a)), shingles(doc(b))))


def coherence(snap: Snapshot, tup: IdeaTuple) -> float:
    scores = [pair_support(snap, tup.angle, tup.persona),
              pair_support(snap, tup.persona, tup.emotion),
              pair_support(snap, tup.angle, tup.emotion),
              max(pair_support(snap, tup.format, tup.angle), 0.2 if snap.linked(tup.format, tup.persona) else 0.0)]
    if tup.structure is not None:
        scores.append(max(pair_support(snap, tup.structure, tup.format), 0.2))
    if tup.live_hook is not None:
        scores.append(_text_support(snap, tup.live_hook, tup.angle))
    return sum(scores) / len(scores)


# ── Emotion prior ──

def emotion_prior(snap: Snapshot, emotion_id: int) -> float:
    weights = [float(n["meta"].get("weight") or 0) for n in snap.of_type("emotion")]
    top = max(weights, default=0.0) or 1.0
    weight = float(snap.nodes.get(emotion_id, {}).get("meta", {}).get("weight") or DEFAULT_PRIOR)
    return min(1.0, weight / top)


# ── Feedback weights (naive-Bayes-style log-odds per feature value) ──

@dataclass
class FeatureWeights:
    weights: dict[str, float]
    pos: Counter
    neg: Counter
    n_pos: int
    n_neg: int
    alpha: float = SMOOTHING

    def score(self, features: Iterable[str]) -> float:
        """tanh(sum of log-odds / 2): -1 (looks like the rejects) .. +1 (looks like the saves)."""
        return math.tanh(sum(self.weights.get(f, 0.0) for f in features) / 2)


def target_features(snap: Snapshot, node_id: int) -> dict[str, list[str]]:
    """slot -> feature keys describing a feedback target.

    Ideas: their derived_from members. Hooks/scripts/others: slot-type neighbours, plus (for a
    hook) the persona/emotion of the script it opens.
    """
    node = snap.nodes.get(node_id)
    if node is None:
        return {}
    found: dict[str, set[int]] = defaultdict(set)
    if node["type"] == "idea":
        for dst, etype in snap.out.get(node_id, ()):
            dtype = snap.nodes.get(dst, {}).get("type")
            if etype == "derived_from" and dtype in SLOTS:
                found[dtype].add(dst)
    else:
        for other in snap.neighbours(node_id):
            otype = snap.nodes[other]["type"]
            if otype in SLOTS:
                found[otype].add(other)
            elif node["type"] == "hook" and otype == "script":
                for second in snap.neighbours(other):
                    stype = snap.nodes[second]["type"]
                    if stype in ("persona", "emotion"):
                        found[stype].add(second)
    return {slot: [f"{slot}:{i}" for i in sorted(ids)] for slot, ids in found.items()}


def latest_feedback(db: WMVDB) -> list[dict]:
    """The latest save/pick/reject per node target (cold start = the ingested client picks/rejects)."""
    latest: dict[int, dict] = {}
    for row in db.conn.execute(
        "SELECT * FROM feedback WHERE target_kind='node' AND action IN ('picked','saved','rejected') ORDER BY id"
    ):
        latest[row["target"]] = dict(row)
    return list(latest.values())


def compute_weights(db: WMVDB, snap: Snapshot | None = None, alpha: float = SMOOTHING) -> FeatureWeights:
    """Smoothed log-odds per feature value, relative to the overall save rate (unseen features = 0)."""
    snap = snap or Snapshot.load(db)
    pos: Counter = Counter()
    neg: Counter = Counter()
    n_pos = n_neg = 0
    for row in latest_feedback(db):
        per_slot = target_features(snap, row["target"])
        if row["action"] in POSITIVE_ACTIONS:
            n_pos += 1
            for feats in per_slot.values():
                pos.update(feats)
        else:
            n_neg += 1
            slots = REASON_SLOTS.get(row["reason_tag"], tuple(per_slot))
            for slot in slots:
                neg.update(per_slot.get(slot, []))
    p0 = (n_pos + 1) / (n_pos + n_neg + 2)
    base = math.log(p0 / (1 - p0))
    weights = {
        f: math.log((pos[f] + alpha * p0) / (neg[f] + alpha * (1 - p0))) - base
        for f in set(pos) | set(neg)
    }
    return FeatureWeights(weights, pos, neg, n_pos, n_neg, alpha)


# ── Novelty corpus ──

def _signature(snap: Snapshot, node_id: int) -> str:
    node = snap.nodes[node_id]
    members = [snap.title(o) for o in snap.neighbours(node_id) if snap.nodes[o]["type"] in SLOTS]
    return " ".join([node["title"], *members])


def novelty_corpus(snap: Snapshot) -> list[str]:
    """Existing scripts and ideas, as title + the titles of their angle/persona/emotion/format members."""
    return [_signature(snap, n["id"]) for n in snap.nodes.values() if n["type"] in ("script", "idea")]


def text_corpus(snap: Snapshot) -> list[str]:
    docs = []
    for n in snap.nodes.values():
        if n["type"] == "script":
            docs.append(f"{n['title']} {n['body']}")
        elif n["type"] == "idea":
            docs.append(f"{n['title']} {n['body']}")
        elif n["type"] == "hook":
            docs.append(n["title"])
    return docs


def tuple_text(snap: Snapshot, tup: IdeaTuple) -> str:
    return " ".join(snap.title(i) for i in tup.members().values())


# ── Ranking ──

def score_tuple(snap: Snapshot, tup: IdeaTuple, sim: Similarity, fw: FeatureWeights,
                weights: ScoreWeights = DEFAULT_WEIGHTS) -> Candidate:
    cand = Candidate(tup, weights=weights)
    cand.novelty = 1.0 - sim.max_similarity(tuple_text(snap, tup))
    cand.coherence = coherence(snap, tup)
    cand.prior = emotion_prior(snap, tup.emotion)
    cand.feedback = fw.score(tup.features())
    cand.total = (weights.novelty * cand.novelty + weights.coherence * cand.coherence
                  + weights.prior * cand.prior + weights.feedback * cand.feedback)
    return cand


def tuple_similarity(a: IdeaTuple, b: IdeaTuple) -> float:
    share = {"angle": 0.35, "persona": 0.30, "emotion": 0.15, "format": 0.20}
    s = sum(w for slot, w in share.items() if getattr(a, slot) == getattr(b, slot))
    if a.structure is not None and a.structure == b.structure:
        s += 0.1
    if a.live_hook is not None and a.live_hook == b.live_hook:
        s += 0.1
    return min(1.0, s)


def mmr_select(cands: list[Candidate], n: int, lam: float = 0.7, max_per_angle: int | None = None,
               shortlist: int = 400) -> list[Candidate]:
    """Maximal marginal relevance: trade score against similarity to what's already picked."""
    remaining = sorted(cands, key=lambda c: (-c.total, c.tuple.core()))[:max(shortlist, n)]
    picked: list[Candidate] = []
    per_angle: Counter = Counter()
    while remaining and len(picked) < n:
        def gain(c: Candidate) -> float:
            redundancy = max((tuple_similarity(c.tuple, p.tuple) for p in picked), default=0.0)
            return lam * c.total - (1 - lam) * redundancy
        allowed = [c for c in remaining if max_per_angle is None or per_angle[c.tuple.angle] < max_per_angle]
        if not allowed:
            allowed = remaining
        best = max(allowed, key=lambda c: (gain(c), -remaining.index(c)))
        picked.append(best)
        per_angle[best.tuple.angle] += 1
        remaining.remove(best)
    return picked


def derive_seed(filters: Filters, n: int, mode: str, idea_count: int) -> int:
    key = json.dumps({"f": asdict(filters), "n": n, "m": mode, "i": idea_count}, sort_keys=True)
    return zlib.crc32(key.encode())


def existing_cores(snap: Snapshot) -> set[tuple[int, ...]]:
    cores = set()
    for n in snap.of_type("idea"):
        members = target_features(snap, n["id"])
        ids = [int(members[s][0].split(":")[1]) if members.get(s) else None for s in REQUIRED_SLOTS]
        if all(i is not None for i in ids):
            cores.add(tuple(ids))
    return cores


def rank(db: WMVDB, n: int = 10, filters: Filters | None = None, mode: str = "gap", seed: int | None = None,
         weights: ScoreWeights = DEFAULT_WEIGHTS, similarity: Similarity | None = None,
         pool_size: int = POOL_SIZE, lam: float = 0.7) -> tuple[list[Candidate], dict]:
    """Score a seeded candidate pool and return the MMR top N (no LLM calls)."""
    filters = filters or Filters()
    seed_formats(db)
    seed_live_hooks(db)
    snap = Snapshot.load(db)
    pools = constrained_pools(snap, filters)
    if seed is None:
        seed = derive_seed(filters, n, mode, len(snap.of_type("idea")))
    rng = random.Random(seed)
    pool = sample_pool(pools, rng, pool_size, force_structure=filters.structure_id is not None,
                       force_live_hook=filters.live_hook_id is not None)
    used = existing_cores(snap)
    pool = [t for t in pool if t.core() not in used] or pool
    sim = similarity or JaccardSimilarity()
    sim.fit(novelty_corpus(snap))
    fw = compute_weights(db, snap)
    cands = [score_tuple(snap, t, sim, fw, weights) for t in pool]
    angle_cap = None if len(pools["angle"]) == 1 else max(1, math.ceil(n / 3))
    top = mmr_select(cands, n, lam=lam, max_per_angle=angle_cap)
    return top, {"snapshot": snap, "seed": seed, "pool": len(pool), "weights": fw}


# ── Generation ──

class TextClient(Protocol):
    def analyze_text(self, prompt: str, system: str | None = None, max_tokens: int = 2048,
                     disable_thinking: bool = False) -> str: ...


def make_client(mock: bool | None = None) -> TextClient:
    if mock or (mock is None and config.MOCK_PROVIDERS):
        return MockIdeaClient()
    from .extract import make_client as make_gemini_client
    return make_gemini_client()


def _tuple_view(snap: Snapshot, tup: IdeaTuple) -> TupleText:
    angle, persona = snap.nodes[tup.angle], snap.nodes[tup.persona]
    live = snap.nodes.get(tup.live_hook) if tup.live_hook else None
    return TupleText(
        angle=angle["title"], angle_note=angle["meta"].get("subtitle") or angle["body"][:160],
        persona=persona["title"], persona_note=(persona["body"] or persona["meta"].get("trigger", ""))[:160],
        emotion=snap.title(tup.emotion), format=snap.title(tup.format),
        structure=snap.title(tup.structure) if tup.structure else None,
        live_hook=live["title"] if live else None, live_hook_note=live["body"][:160] if live else None)


def brand_context(db: WMVDB, snap: Snapshot) -> BrandContext:
    rules, keepers = load_brand_rules()
    positives, negatives = [], []
    rows = db.conn.execute(
        "SELECT target, action, reason_tag, notes FROM feedback WHERE target_kind='node' "
        "AND action IN ('saved','picked','rejected') ORDER BY (source='web') DESC, id DESC LIMIT 60").fetchall()
    for row in rows:
        node = snap.nodes.get(row["target"])
        if node is None:
            continue
        text = node["title"]
        if node["type"] == "idea":
            hooks = node["meta"].get("hooks", {})
            text = f"{node['title']}: {node['meta'].get('pitch', '')} Hooks: " + " / ".join(hooks.values())
        if row["action"] == "rejected" and len(negatives) < 5:
            reason = row["reason_tag"] if row["reason_tag"] not in ("client_reject", "") else "client rejected"
            negatives.append((text, reason + (f" ({row['notes']})" if row["notes"] and node["type"] == "idea" else "")))
        elif row["action"] != "rejected" and len(positives) < 5:
            positives.append(text)
    tokens = tuple(n["title"] for n in snap.of_type("live_hook") if n["title"].startswith("{{"))[:4]
    return BrandContext(rules=rules, keepers=keepers, positives=positives, negatives=negatives,
                        tokens=tokens or BrandContext().tokens)


def _estimate_cost(prompt: str, output_chars: int = 1500) -> float:
    from .extract import estimate_cost_usd
    return estimate_cost_usd(len(prompt) + len(IDEA_SYSTEM), output_chars)


RATE_LIMIT_RETRIES = 4
MAX_RETRY_WAIT_SECONDS = 90
_RETRY_DELAY_RE = re.compile(r"retryDelay'?\"?:\s*'?\"?(\d+(?:\.\d+)?)s")


def _analyze_with_backoff(client: TextClient, prompt: str) -> str:
    """Retry rate-limit / overload errors (free-tier Gemini allows ~5 requests a minute), waiting as asked."""
    from .gemini import is_transient
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        try:
            return client.analyze_text(prompt, system=IDEA_SYSTEM, max_tokens=2048, disable_thinking=True)
        except Exception as e:  # noqa: BLE001
            if not is_transient(e) or attempt == RATE_LIMIT_RETRIES:
                raise
            match = _RETRY_DELAY_RE.search(str(e))
            delay = float(match.group(1)) + 1 if match else 6.0 * (2 ** attempt)
            if delay > MAX_RETRY_WAIT_SECONDS:  # a daily quota says "come back in hours": fail now, don't hang
                raise
            time.sleep(delay)
    raise AssertionError("unreachable")


def _call_with_retry(client: TextClient, build, parse) -> tuple[Any, list[str], float, str | None]:
    """One call, one retry on bad JSON or brand flags. Returns (parsed, flags, cost, error)."""
    flags: list[str] = []
    cost = 0.0
    error = None
    parsed = None
    for attempt in range(2):
        prompt = build(flags if attempt else None)
        try:
            raw = _analyze_with_backoff(client, prompt)
        except Exception as e:  # noqa: BLE001 — one failed idea must not sink the whole batch
            return None, flags, cost, f"{type(e).__name__}: {str(e)[:200]}"
        cost += _estimate_cost(prompt, len(raw or ""))
        try:
            parsed = parse(raw)
        except IdeaParseError as e:
            error, flags = str(e), [f"output was not the JSON contract: {e}"]
            continue
        text = " ".join(idea_text(p) for p in (parsed if isinstance(parsed, list) else [parsed]))
        flags = brand_flags(text)
        error = None
        if not flags:
            break
    return parsed, flags, cost, error


def _unique_title(db: WMVDB, title: str) -> str:
    candidate, i = title, 2
    while db.find_node("idea", candidate) is not None:
        candidate, i = f"{title} ({i})", i + 1
    return candidate


def store_idea(db: WMVDB, snap: Snapshot, cand: Candidate, idea: dict, *, mode: str, model: str, seed: int,
               flags: list[str], extra: dict | None = None) -> int:
    hooks = idea["hooks"]
    body = "\n".join([idea["pitch"], *(f"{k}: {v}" for k, v in hooks.items())])
    text_novelty = 1.0 - _fitted_jaccard(text_corpus(snap)).max_similarity(idea_text(idea))
    meta = {"pitch": idea["pitch"], "hooks": hooks, "format": idea["format"], "mode": mode, "model": model,
            "seed": seed, "score": {**cand.breakdown(), "text_novelty": round(text_novelty, 4)},
            "tuple": {slot: {"id": i, "title": snap.title(i)} for slot, i in cand.tuple.members().items()},
            "brand_flags": flags, **(extra or {})}
    if idea.get("beats"):
        meta["beats"] = idea["beats"]
    idea_id = db.upsert_node("idea", _unique_title(db, idea["title"]), body=body, status="new",
                             source_file=IDEA_SOURCE, source_anchor=f"discover:{mode}", meta=meta, commit=False)
    for slot, member in cand.tuple.members().items():
        db.upsert_edge(idea_id, member, "derived_from", weight=1.0, evidence=f"idea tuple: {slot}", commit=False)
    ideas_store.init_discovered(db, idea_id)
    return idea_id


def _fitted_jaccard(corpus: list[str]) -> JaccardSimilarity:
    sim = JaccardSimilarity()
    sim.fit(corpus)
    return sim


def _check_budget(db: WMVDB, calls: int, prompt_chars: int) -> None:
    from .extract import estimate_cost_usd
    projected = calls * 2 * estimate_cost_usd(prompt_chars, 2048 * 4)
    if db.spent_today_usd() + projected > config.WMV_DAILY_USD_CAP:
        raise BudgetExceeded(f"WMV_DAILY_USD_CAP ${config.WMV_DAILY_USD_CAP:.2f} would be exceeded "
                             f"(spent today ${db.spent_today_usd():.4f}, this run up to ${projected:.4f}).")


class BudgetExceeded(RuntimeError):
    """The soft daily LLM cap would be exceeded."""


def discover(db: WMVDB, n: int = 10, filters: Filters | None = None, mode: str = "gap",
             client: TextClient | None = None, seed: int | None = None, weights: ScoreWeights = DEFAULT_WEIGHTS,
             similarity: Similarity | None = None, concurrency: int | None = None) -> dict:
    """Rank tuples, generate copy for the top N (gap) or 3 variants of a structure (transfer), store ideas."""
    filters = filters or Filters()
    if mode not in ("gap", "transfer"):
        raise DiscoveryError("mode must be 'gap' or 'transfer'")
    if mode == "transfer":
        if filters.structure_id is None:
            raise DiscoveryError("transfer mode needs structure_id")
        n = 3
    n = max(1, min(int(n), MAX_IDEAS))
    top, info = rank(db, n, filters, mode, seed, weights, similarity)
    snap: Snapshot = info["snapshot"]
    client = client or make_client()
    model = getattr(client, "model_name", config.WMV_GEMINI_MODEL)
    brand = brand_context(db, snap)
    views = [_tuple_view(snap, c.tuple) for c in top]
    if not isinstance(client, MockIdeaClient):
        _check_budget(db, 1 if mode == "transfer" else len(top), 6000)

    ideas: list[int] = []
    errors: list[str] = []
    cost = 0.0
    if mode == "transfer":
        structure = snap.nodes[filters.structure_id]  # type: ignore[index]
        notes = structure["body"] or structure["meta"].get("transferable_pattern", "")
        parsed, flags, cost, error = _call_with_retry(
            client, lambda f: build_transfer_prompt(structure["title"], notes, views, brand, f),
            lambda raw: parse_variants(raw, len(top)))
        if error or parsed is None:
            errors.append(error or "no output")
        else:
            for cand, variant in zip(top, parsed):
                ideas.append(store_idea(db, snap, cand, variant, mode=mode, model=model, seed=info["seed"],
                                        flags=brand_flags(idea_text(variant)),
                                        extra={"structure": structure["title"]}))
    else:
        workers = max(1, min(concurrency or config.IDEAS_CONCURRENCY, len(top)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(
                lambda view: _call_with_retry(client, lambda f: build_idea_prompt(view, brand, f), parse_idea), views))
        for cand, (parsed, flags, call_cost, error) in zip(top, results):
            cost += call_cost
            if error or parsed is None:
                errors.append(error or "no output")
                continue
            ideas.append(store_idea(db, snap, cand, parsed, mode=mode, model=model, seed=info["seed"], flags=flags))
    db.conn.commit()
    if isinstance(client, MockIdeaClient):
        cost = 0.0
    db.record_job("ideas.discover", {"n": n, "mode": mode, "filters": asdict(filters), "seed": info["seed"]},
                  "done" if ideas else "failed", cost, result={"ideas": ideas, "errors": errors},
                  error="; ".join(errors) or None)
    return {"ideas": [idea_dict(db, i) for i in ideas], "errors": errors, "seed": info["seed"],
            "pool": info["pool"], "cost_usd": round(cost, 6), "mode": mode}


# ── Read / feedback / grid ──

def idea_dict(db: WMVDB, idea_id: int) -> dict:
    row = db.get_node(idea_id)
    if row is None or row["type"] != "idea":
        raise DiscoveryError(f"Idea {idea_id} not found")
    meta = json.loads(row["meta_json"] or "{}")
    members = db.conn.execute(
        "SELECT n.id, n.type, n.title, n.status FROM edges e JOIN nodes n ON n.id=e.dst "
        "WHERE e.src=? AND e.type='derived_from' ORDER BY n.type", (idea_id,)).fetchall()
    fb = db.conn.execute("SELECT action, reason_tag, notes, created_at FROM feedback WHERE target_kind='node' "
                         "AND target=? AND source='web' ORDER BY id DESC LIMIT 1", (idea_id,)).fetchone()
    return {"id": row["id"], "title": row["title"], "status": row["status"], "pitch": meta.get("pitch", ""),
            "hooks": meta.get("hooks", {}), "format": meta.get("format", ""), "score": meta.get("score", {}),
            "mode": meta.get("mode", ""), "beats": meta.get("beats", []), "brand_flags": meta.get("brand_flags", []),
            "provenance": [dict(m) for m in members], "created_at": row["created_at"],
            "feedback": dict(fb) if fb else None, "source_file": row["source_file"],
            "source_anchor": row["source_anchor"]}


def list_ideas(db: WMVDB, status: str | None = None, limit: int = 200) -> list[dict]:
    sql, params = "SELECT id FROM nodes WHERE type='idea' AND source_file=?", [IDEA_SOURCE]
    if status and status != "all":
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    return [idea_dict(db, r["id"]) for r in db.conn.execute(sql, params).fetchall()]


_ACTIONS = {"save": "saved", "saved": "saved", "reject": "rejected", "rejected": "rejected"}


def record_feedback(db: WMVDB, idea_id: int, action: str, reason_tag: str = "", note: str | None = None,
                    source: str = "web") -> dict:
    stored = _ACTIONS.get((action or "").lower())
    if stored is None:
        raise DiscoveryError("action must be 'save' or 'reject'")
    reason_tag = (reason_tag or "").strip().lower()
    if stored == "rejected" and not reason_tag:
        reason_tag = "other"
    if reason_tag and reason_tag not in REASON_TAGS:
        raise DiscoveryError(f"reason_tag must be one of {list(REASON_TAGS)}")
    row = db.get_node(idea_id)
    if row is None or row["type"] != "idea":
        raise DiscoveryError(f"Idea {idea_id} not found")
    db.conn.execute("DELETE FROM feedback WHERE target_kind='node' AND target=? AND source=? "
                    "AND action IN ('saved','rejected')", (idea_id, source))
    db.add_feedback(idea_id, stored, reason_tag, (note or "")[:1000] or None, source=source, commit=False)
    db.set_status(idea_id, stored, commit=False)
    db.conn.commit()
    return idea_dict(db, idea_id)


def gap_grid(db: WMVDB) -> dict:
    """angle x persona matrix: idea/script counts, best idea score, and whether the graph links the pair."""
    seed_live_hooks(db)
    snap = Snapshot.load(db)
    pools = slot_pools(snap)
    cells: dict[tuple[int, int], dict] = {}
    for a in pools["angle"]:
        for p in pools["persona"]:
            cells[(a, p)] = {"angle_id": a, "persona_id": p, "ideas": 0, "saved": 0, "rejected": 0, "scripts": 0,
                             "best_score": None, "linked": pair_support(snap, a, p)}
    for idea in snap.of_type("idea"):
        members = target_features(snap, idea["id"])
        angles = [int(f.split(":")[1]) for f in members.get("angle", [])]
        personas = [int(f.split(":")[1]) for f in members.get("persona", [])]
        total = idea["meta"].get("score", {}).get("total")
        for key in itertools.product(angles, personas):
            cell = cells.get(key)
            if cell is None:
                continue
            cell["ideas"] += 1
            if idea["status"] in ("saved", "rejected"):
                cell[idea["status"]] += 1
            if total is not None and idea["status"] != "rejected":
                cell["best_score"] = max(cell["best_score"] or total, total)
    for script in snap.of_type("script"):
        near = snap.neighbours(script["id"])
        hooks = {h for h in near if snap.nodes[h]["type"] == "hook"}
        angles = {i for i in near if snap.nodes[i]["type"] == "angle"}
        angles |= {a for h in hooks for a in snap.neighbours(h, "angle")}
        for idea_id in (i for i in near if snap.nodes[i]["type"] == "idea"):
            angles |= snap.neighbours(idea_id, "angle")
        personas = {i for i in near if snap.nodes[i]["type"] == "persona"}
        for key in itertools.product(angles, personas):
            if key in cells:
                cells[key]["scripts"] += 1
    for row in db.conn.execute("SELECT idea_id FROM scripts WHERE idea_id IS NOT NULL"):
        for key in itertools.product(snap.neighbours(row["idea_id"], "angle"), snap.neighbours(row["idea_id"], "persona")):
            if key in cells:
                cells[key]["scripts"] += 1

    def info(i: int) -> dict:
        return {"id": i, "title": snap.title(i), "code": snap.nodes[i]["meta"].get("code", "")}

    return {"angles": [info(a) for a in pools["angle"]], "personas": [info(p) for p in pools["persona"]],
            "cells": list(cells.values())}


def weights_debug(db: WMVDB, limit: int = 200) -> dict:
    snap = Snapshot.load(db)
    fw = compute_weights(db, snap)
    rows = []
    for key, w in sorted(fw.weights.items(), key=lambda kv: kv[1]):
        slot, _, node_id = key.partition(":")
        rows.append({"feature": key, "slot": slot, "title": snap.title(int(node_id)), "weight": round(w, 4),
                     "pos": fw.pos[key], "neg": fw.neg[key]})
    return {"n_pos": fw.n_pos, "n_neg": fw.n_neg, "alpha": fw.alpha, "score_weights": asdict(DEFAULT_WEIGHTS),
            "features": rows[:limit] if len(rows) <= limit else rows[: limit // 2] + rows[-limit // 2:]}
