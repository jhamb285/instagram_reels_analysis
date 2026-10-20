"""Deterministic parsers for the WMV marketing + video sources → mind-map nodes/edges.

Each `parse_*` function is pure: it takes file text and returns a `ParseResult` of node,
edge and feedback records. `ingest_all` reads the real files, runs every parser, and loads
the records with upserts keyed on (type, normalized title), so re-ingest never duplicates.

Every node carries `source_file` (as `<root>:<relative path>`) and `source_anchor`.
Skipped on purpose: WMV_NOTEBOOKLM_DUMP.md (duplicate) and the dead 30-day calendar.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import config
from .db import WMVDB, normalize_title
from .mdparse import (
    bullet_fields, clean, find_table, first_paragraph, iter_tables, quoted, region, sections, slug,
)

# ── Records ──


@dataclass(frozen=True)
class Ref:
    """Points at a node by title, or by a meta key/value (e.g. ('code', 'A7'))."""
    type: str
    title: str | None = None
    meta: tuple[str, Any] | None = None
    autocreate: bool = False


@dataclass
class NodeRec:
    type: str
    title: str
    body: str = ""
    status: str | None = None
    anchor: str | None = None
    meta: dict = field(default_factory=dict)
    source: str | None = None  # overrides ParseResult.source


@dataclass
class EdgeRec:
    src: Ref
    dst: Ref
    type: str
    weight: float = 1.0
    evidence: str | None = None


@dataclass
class FeedbackRec:
    target: Ref
    action: str
    reason_tag: str = ""
    notes: str | None = None


@dataclass
class ParseResult:
    source: str
    nodes: list[NodeRec] = field(default_factory=list)
    edges: list[EdgeRec] = field(default_factory=list)
    feedback: list[FeedbackRec] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def count(self, node_type: str) -> int:
        return sum(1 for n in self.nodes if n.type == node_type)


# ── Pillar resolver ──

_KEEP_UPPER = {"FOMO", "IKEA", "AI", "WMV", "ID"}
_EXTRA_PILLAR_ALIASES = {
    "aspirational id": 17, "aspirational": 17, "curiosity": 7, "temporal scarcity": 4,
    "commitment": 22, "consistency": 22, "paradox": 10, "bandwagon": 3, "tribalism": 5,
    "peak-end": 12, "mere exposure": 11, "zeigarnik": 9, "ikea": 19, "pratfall": 21,
}
# Distinctive names safe to count in free prose (generic words like "identity" are excluded).
_SCAN_ALIASES = {
    "fomo": 1, "loss aversion": 2, "social proof": 3, "bandwagon": 3, "scarcity": 4,
    "tribalism": 5, "reciprocity": 6, "curiosity gap": 7, "anchoring": 8, "zeigarnik": 9,
    "paradox of choice": 10, "decision fatigue": 10, "mere exposure": 11, "peak-end": 12,
    "endowment": 13, "cognitive fluency": 14, "authority bias": 15, "nostalgia": 16,
    "aspirational identity": 17, "contrast effect": 18, "ikea effect": 19, "reactance": 20,
    "pratfall": 21, "foot-in-the-door": 22,
}


def pretty_title(raw: str) -> str:
    def fix(m: re.Match) -> str:
        word = m.group(0)
        return word if word in _KEEP_UPPER else word.capitalize()
    return re.sub(r"[A-Z][A-Z']+(?:-[A-Z']+)*", fix, clean(raw))


class PillarResolver:
    def __init__(self, pillars: list[tuple[int, str]]):
        self.titles = {num: title for num, title in pillars}
        self.by_alias: dict[str, str] = {}
        for num, title in pillars:
            for alias in self._aliases(title):
                self.by_alias.setdefault(alias, title)
        for alias, num in _EXTRA_PILLAR_ALIASES.items():
            if num in self.titles:
                self.by_alias.setdefault(alias, self.titles[num])

    @staticmethod
    def _aliases(title: str) -> set[str]:
        raw = clean(title).lower()
        base = re.sub(r"\(.*?\)", "", raw).strip()
        parts = {raw, base}
        parts.update(re.findall(r"\((.*?)\)", raw))
        parts.update(re.split(r"\s*[/+&]\s*", base))
        out: set[str] = set()
        for part in parts:
            alias = re.sub(r"^the ", "", normalize_title(part))
            out.add(alias)
            out.add(re.sub(r" (effect|bias|rule)$", "", alias))
        return {a for a in out if a}

    def resolve(self, label: str) -> str | None:
        text = clean(label).split(" — ")[0]
        key = normalize_title(re.sub(r"\(.*?\)", "", text))
        for candidate in (key, re.sub(r"^the ", "", key), re.sub(r" (effect|bias|rule)$", "", key)):
            if candidate in self.by_alias:
                return self.by_alias[candidate]
        inner = re.findall(r"\(([^)]*)\)", text)
        if inner:
            first = normalize_title(inner[0]).split(" ")[0]
            return self.by_alias.get(first)
        return None

    def resolve_many(self, label: str) -> tuple[list[str], list[str]]:
        found, missing = [], []
        for part in re.split(r"\s*\+\s*", clean(label).split(" — ")[0]):
            if not part.strip():
                continue
            title = self.resolve(part)
            (found if title else missing).append(title or part.strip())
        return found, missing

    def scan(self, text: str, min_hits: int = 2) -> dict[str, int]:
        """Count distinctive pillar mentions (plus 'Pillar N') in prose."""
        lowered = text.lower()
        hits: dict[str, int] = {}
        for alias, num in _SCAN_ALIASES.items():
            if num not in self.titles:
                continue
            n = len(re.findall(r"(?<![\w-])" + re.escape(alias) + r"(?![\w-])", lowered))
            if n:
                hits[self.titles[num]] = hits.get(self.titles[num], 0) + n
        for m in re.finditer(r"pillar\s+(\d{1,2})\b", lowered):
            num = int(m.group(1))
            if num in self.titles:
                hits[self.titles[num]] = hits.get(self.titles[num], 0) + 1
        return {t: n for t, n in hits.items() if n >= min_hits}


def _split_emotions(raw: str) -> list[str]:
    raw = re.sub(r"\(.*?\)", "", clean(raw)).replace('"', "").replace("\u201c", "").replace("\u201d", "")
    out = []
    for part in re.split(r"\s*/\s*", raw):
        part = part.strip(" \"'.")
        if part and len(part) <= 40:
            out.append(part[:1].upper() + part[1:])
    return out


# ── 1. Psychology framework: pillars, anti-personas, emotions, 50-hook bank ──

def parse_framework(text: str, source: str) -> ParseResult:
    res = ParseResult(source)
    pillar_secs = sections(text, r"^## PILLAR (\d+):\s*(.+)$", level=2)
    for sec in pillar_secs:
        num, raw_title = int(sec.match.group(1)), sec.match.group(2)
        title = pretty_title(raw_title)
        body = sec.body
        principle = re.search(r"\*\*The Principle\*\*:\s*(.+)", body)
        primary = re.search(r"\*\*PRIMARY[^*]*\*\*:\s*(.+)", body)
        secondary = re.search(r"\*\*SECONDARY[^*]*\*\*:\s*(.+)", body)
        hate = re.search(r"\*\*HATE emotion\*\*:\s*(.+)", body)
        deployment = re.search(r"\*\*Deployment\*\*:\s*(.+)", body)
        hooks = [clean(h) for h in re.findall(r"^- [\"“](.+?)[\"”]\s*$",
                                              region_after(body, "**Example Hooks**"), re.M)]
        ideas = [clean(i) for i in re.findall(r"^\d+\.\s+\*\*(.+?)\*\*", body, re.M)]
        res.nodes.append(NodeRec(
            "pillar", title, body=clean(principle.group(1)) if principle else "",
            anchor="#" + slug(sec.heading), status="active",
            meta={"kind": "psychology", "number": num, "hate_emotion": clean(hate.group(1)) if hate else "",
                  "deployment": clean(deployment.group(1)) if deployment else "",
                  "example_hooks": hooks, "content_ideas": ideas},
        ))
        for role, m in (("trigger", primary), ("resolution", secondary)):
            if not m:
                res.warnings.append(f"pillar {num}: no {role} emotion line")
                continue
            for emo in _split_emotions(m.group(1)):
                res.nodes.append(NodeRec("emotion", emo, anchor="#" + slug(sec.heading)))
                res.edges.append(EdgeRec(Ref("pillar", title), Ref("emotion", emo), "evokes_emotion",
                                         1.0 if role == "trigger" else 0.8, evidence=role))
        persona_line = re.search(r"\*\*Anti-Persona\*\*:\s*(.+)", body)
        if persona_line:
            for name in re.findall(r"\*\*\"([^\"]+)\"\*\*", persona_line.group(1)):
                res.nodes.append(NodeRec("persona", name, body=clean(persona_line.group(1).split("—", 1)[-1]),
                                         anchor="#" + slug(sec.heading),
                                         meta={"first_name": name.split()[-1].lower(), "era": "V1"}))
                res.edges.append(EdgeRec(Ref("pillar", title), Ref("persona", name), "targets_persona",
                                         evidence="Anti-Persona"))
    if len(pillar_secs) != 22:
        res.warnings.append(f"expected 22 pillars, found {len(pillar_secs)}")

    resolver = PillarResolver([(n.meta["number"], n.title) for n in res.nodes if n.type == "pillar"])

    gallery = find_table(text, "ANTI-PERSONA GALLERY")
    if gallery:
        c_name, c_desc, c_pillar, c_trig = (gallery.col("anti-persona"), gallery.col("description"),
                                            gallery.col("pillar"), gallery.col("content trigger"))
        for line, cells in gallery.rows:
            name = clean(cells[c_name])
            res.nodes.append(NodeRec("persona", name, body=clean(cells[c_desc]), anchor=f"#part-2:row-{line}",
                                     meta={"first_name": name.split()[-1].lower(),
                                           "content_trigger": clean(cells[c_trig])}))
            pillar = resolver.resolve(cells[c_pillar])
            if pillar:
                res.edges.append(EdgeRec(Ref("pillar", pillar), Ref("persona", name), "targets_persona",
                                         evidence="Anti-persona gallery"))
            else:
                res.warnings.append(f"anti-persona {name}: unresolved pillar {cells[c_pillar]!r}")

    bank = find_table(text, "MASTER HOOK BANK")
    if bank:
        c_hook, c_pillar = bank.col("hook"), bank.col("pillar")
        for line, cells in bank.rows:
            hook = clean(cells[c_hook]).strip("\"“”")
            res.nodes.append(NodeRec("hook", hook, anchor=f"#part-7:row-{line}",
                                     meta={"bank": "v1-50", "number": int(cells[0]) if cells[0].isdigit() else None,
                                           "pillar_tags": clean(cells[c_pillar])}))
            found, missing = resolver.resolve_many(cells[c_pillar])
            for pillar in found:
                res.edges.append(EdgeRec(Ref("hook", hook), Ref("pillar", pillar), "exemplifies"))
            if missing:
                res.warnings.append(f"hook #{cells[0]}: unresolved pillar tags {missing}")
    else:
        res.warnings.append("50-hook bank table not found")
    return res


def region_after(body: str, marker: str) -> str:
    idx = body.find(marker)
    if idx < 0:
        return ""
    rest = body[idx + len(marker):]
    stop = re.search(r"^\*\*[A-Z]", rest, re.M)
    return rest[: stop.start()] if stop else rest


def framework_resolver(result: ParseResult) -> PillarResolver:
    return PillarResolver([(n.meta["number"], n.title) for n in result.nodes if n.type == "pillar"])


# ── 2. MASTER_ANGLES: enemies, emotion weights, A1–A12, KEEP/KILL ──

_ENEMY_PAY = "Pay-to-play discovery"
_ENEMY_LONELY = "Loneliness"
_KNOWN_EMOTIONS = {"relief", "belonging", "curiosity", "fomo", "identity", "discovery", "confidence",
                   "anticipation", "permission", "recognition", "humour", "value", "clarity"}


def _kill_type(item: str) -> str:
    low = item.lower()
    if any(k in low for k in ("calendar", "cadence", "teaser", "newsletter", "series", "content",
                               "format", "engine", "tooling", "carousel", "vlog", "video")):
        return "format"
    return "idea"


def parse_angles(text: str, source: str, resolver: PillarResolver) -> ParseResult:
    res = ParseResult(source)
    for m in re.finditer(r"\*\*Face (\d) — ([^*]+)\*\*\s*\(([^)]+)\):\s*(.+)", text):
        res.nodes.append(NodeRec("enemy", clean(m.group(2)), body=clean(m.group(4)), status="active",
                                 anchor="#the-north-star-read-this-before-writing-anything",
                                 meta={"face": int(m.group(1)), "kind": clean(m.group(3))}))
    weights = re.search(r"Emotion weights[^:]*:\s*(.+)", text)
    if weights:
        for name, pct in re.findall(r"([A-Za-z]+)\s+(\d+)", weights.group(1)):
            res.nodes.append(NodeRec("emotion", name.upper() if name.upper() == "FOMO" else name.capitalize(),
                                     anchor="#the-north-star-read-this-before-writing-anything",
                                     meta={"weight": int(pct) / 100}))
    else:
        res.warnings.append("emotion weights line not found")

    angle_secs = sections(text, r"^### (A\d{1,2})\.\s+(.+)$", level=3)
    angle_text: dict[str, str] = {}
    for sec in angle_secs:
        code, heading = sec.match.group(1), clean(sec.match.group(2))
        name, _, subtitle = heading.partition(" — ")
        title = f"{code} · {name.strip().strip(chr(34))}"
        fields = bullet_fields(sec.body)
        angle_text[code] = sec.body + heading
        meta = {"code": code, "subtitle": subtitle.strip(), **{
            k: clean(v) for k, v in fields.items()
            if k in ("platforms", "guardrail", "depends on", "ready assets", "note", "community flywheel")}}
        res.nodes.append(NodeRec("angle", title, body=first_paragraph(sec.body), status="active",
                                 anchor="#" + slug(sec.heading), meta=meta))
        a_ref = Ref("angle", title)
        psych = fields.get("psychology", "")
        if psych:
            pillars, missing = resolver.resolve_many(psych)
            for pillar in pillars:
                res.edges.append(EdgeRec(a_ref, Ref("pillar", pillar), "uses_psychology", evidence=clean(psych)))
            for label in missing:
                word = normalize_title(re.sub(r"\(.*?\)", "", label)).split(" ")[0]
                if word in _KNOWN_EMOTIONS:
                    res.edges.append(EdgeRec(a_ref, Ref("emotion", word.capitalize(), autocreate=True),
                                             "evokes_emotion", evidence=clean(psych)))
        enemy = fields.get("enemy face", "").lower()
        if enemy.startswith("pay-to-play"):
            res.edges.append(EdgeRec(a_ref, Ref("enemy", _ENEMY_PAY), "fights_enemy", evidence=clean(fields["enemy face"])))
        elif enemy.startswith("loneliness"):
            res.edges.append(EdgeRec(a_ref, Ref("enemy", _ENEMY_LONELY), "fights_enemy", evidence="Enemy face"))
        if "under-stimulation" in sec.body.lower():
            res.edges.append(EdgeRec(a_ref, Ref("enemy", "Under-stimulation", autocreate=True), "fights_enemy",
                                     evidence="the under-stimulation villain"))
        for persona in re.split(r",\s*", clean(fields.get("personas", ""))):
            persona = re.sub(r"\(.*?\)", "", persona).strip()
            if persona:
                res.edges.append(EdgeRec(a_ref, Ref("persona", persona, autocreate=True), "targets_persona"))
        for hook in quoted(fields.get("hooks", "")):
            res.nodes.append(NodeRec("hook", clean(hook), anchor="#" + slug(sec.heading),
                                     meta={"bank": "angles", "angle": code}))
            res.edges.append(EdgeRec(Ref("hook", clean(hook)), a_ref, "exemplifies"))
    if len(angle_secs) != 12:
        res.warnings.append(f"expected 12 angles, found {len(angle_secs)}")

    _parse_keep_kill(text, res, angle_text)
    return res


def _angle_ref(code: str) -> Ref:
    return Ref("angle", meta=("code", code))


def _parse_keep_kill(text: str, res: ParseResult, angle_text: dict[str, str]) -> None:
    kill = find_table(text, "KILL (stop using")
    if kill is None:
        res.warnings.append("KILL table not found")
    else:
        for line, cells in kill.rows:
            item, why = clean(cells[0]), clean(cells[1]) if len(cells) > 1 else ""
            node_type = _kill_type(item)
            res.nodes.append(NodeRec(node_type, item, body=why, status="killed",
                                     anchor=f"#kill-stop-using-contradicts-approved-direction:row-{line}",
                                     meta={"kill_list": True}))
            killers = set(re.findall(r"\bA(\d{1,2})\b", why))
            markers = re.findall(r"#\w+", item) + [q for q in quoted(cells[0]) if len(q) > 6]
            for code, body in angle_text.items():
                if any(mk.lower() in body.lower() for mk in markers):
                    killers.add(code[1:])
            for num in sorted(killers):
                res.edges.append(EdgeRec(_angle_ref(f"A{num}"), Ref(node_type, item), "kills", evidence=why))

    keep = find_table(text, "KEEP (survives")
    if keep is None:
        res.warnings.append("KEEP table not found")
        return
    for line, cells in keep.rows:
        item, slots = clean(cells[0]), clean(cells[1]) if len(cells) > 1 else ""
        codes = re.findall(r"\bA(\d{1,2})\b", slots)
        if item.lower().startswith("research threads"):
            threads = re.findall(r"\d{2}", item)
            for thread_no, num in zip(threads, codes):
                res.edges.append(EdgeRec(Ref("story_thread", meta=("thread_no", thread_no)),
                                         _angle_ref(f"A{num}"), "exemplifies", evidence=f"KEEP: {item} → {slots}"))
            continue
        node_type = _kill_type(item)
        res.nodes.append(NodeRec(node_type, item, body=f"Slots into: {slots}", status="active",
                                 anchor=f"#keep-survives-slots-into-an-angle-above:row-{line}",
                                 meta={"keep_list": True}))
        for num in codes:
            res.edges.append(EdgeRec(Ref(node_type, item), _angle_ref(f"A{num}"), "derived_from",
                                     evidence=f"KEEP → {slots}"))


# ── 3. REF_01 personas ──

def parse_personas(text: str, source: str, resolver: PillarResolver) -> ParseResult:
    res = ParseResult(source)
    active = find_table(text, "FULL ACTIVE PERSONA LIBRARY")
    scan = find_table(text, "QUICK SCAN")
    new = find_table(text, "NEW PERSONAS")
    active_names: dict[str, str] = {}
    if active is None:
        res.warnings.append("active persona library table not found")
    else:
        c_name, c_trig, c_era = active.col("name"), active.col("trigger"), active.col("era")
        for _, cells in active.rows:
            name = clean(cells[c_name])
            active_names[normalize_title(name)] = clean(cells[c_trig])
            res.nodes.append(NodeRec("persona", name, status="active", anchor="#v2-full-active-persona-library-14",
                                     meta={"first_name": name.split()[-1].lower(), "trigger": clean(cells[c_trig]),
                                           "era": clean(cells[c_era]), "v2_active": True}))
    if new is not None:
        c_name, c_trig, c_use = new.col("name"), new.col("trigger"), new.col("primary use")
        for _, cells in new.rows:
            name = clean(cells[c_name])
            res.nodes.append(NodeRec("persona", name, body=clean(cells[c_use]), anchor="#-new-personas--confirmed-may-15-2026",
                                     meta={"trigger": clean(cells[c_trig])}))
    if scan is None:
        res.warnings.append("quick-scan persona table not found")
    else:
        c_name, c_one, c_trig, c_lie, c_str = (scan.col("name"), scan.col("one-liner"), scan.col("trigger"),
                                               scan.col("the lie"), scan.col("strength"))
        for line, cells in scan.rows:
            name = clean(cells[c_name])
            is_active = normalize_title(name) in active_names
            res.nodes.append(NodeRec(
                "persona", name, body=clean(cells[c_one]), status="active" if is_active else "killed",
                anchor=f"#quick-scan--all-23:row-{line}",
                meta={"first_name": name.split()[-1].lower(), "trigger": clean(cells[c_trig]),
                      "lie": clean(cells[c_lie]), "strength": cells[c_str].count("⭐"),
                      **({} if is_active else {"archived": "not in the V2 active 14"})}))
    for rec in list(res.nodes):
        trigger = rec.meta.get("trigger", "")
        pillars, _ = resolver.resolve_many(trigger.replace(" (anti-)", ""))
        for pillar in pillars:
            res.edges.append(EdgeRec(Ref("pillar", pillar), Ref("persona", rec.title), "targets_persona",
                                     evidence=f"trigger: {trigger}"))
        for word in re.split(r"\s*\+\s*", trigger.lower()):
            if word in _KNOWN_EMOTIONS:
                res.edges.append(EdgeRec(Ref("persona", rec.title), Ref("emotion", word.capitalize(), autocreate=True),
                                         "evokes_emotion", evidence=f"trigger: {trigger}"))
    return res


# ── 4. REF_03 emotions ──

def parse_emotions(text: str, source: str) -> ParseResult:
    res = ParseResult(source)
    for sec in sections(text, r"^### OPTION (\d+):\s*\*\*([A-Z]+)\*\*(.*)$", level=3):
        name = sec.match.group(2).capitalize()
        feels = re.search(r"\*\*What it feels like\*\*:\s*(.+)", sec.body)
        sample = re.search(r"\*\*Sample hook\*\*:\s*(.+)", sec.body)
        taglines = [clean(t) for t in re.findall(r"^\s+\d+\.\s+\*\*(.+?)\*\*", sec.body, re.M)]
        res.nodes.append(NodeRec("emotion", name, body=clean(feels.group(1)) if feels else "", status="active",
                                 anchor="#" + slug(sec.heading),
                                 meta={"brand_option": int(sec.match.group(1)), "taglines": taglines,
                                       "sample_hook": clean(sample.group(1)).strip('"') if sample else "",
                                       "recommended": "✅" in sec.match.group(3)}))
    if res.count("emotion") != 7:
        res.warnings.append(f"expected 7 emotion options, found {res.count('emotion')}")
    return res


def parse_emotion_weights(text: str, source: str) -> ParseResult:
    res = ParseResult(source)
    m = re.search(r"Relief\s+(\d+)%?\s*/\s*Belonging\s+(\d+)%?\s*/\s*Curiosity\s+(\d+)%?\s*/\s*FOMO\s+(\d+)%?\s*/\s*Identity\s+(\d+)", text)
    if not m:
        res.warnings.append("emotion weight line not found")
        return res
    for name, pct in zip(("Relief", "Belonging", "Curiosity", "FOMO", "Identity"), m.groups()):
        res.nodes.append(NodeRec("emotion", name, meta={"weight": int(pct) / 100}))
    return res


# ── 5. REF_02 tone references → creator_ref ──

def parse_tone_refs(text: str, source: str) -> ParseResult:
    res = ParseResult(source)
    locked = find_table(text, "LOCKED V2 VOICE STACK")
    locked_names = {normalize_title(re.sub(r"\(.*?\)", "", clean(c[0]))): clean(c[1]) for _, c in locked.rows} if locked else {}
    dropped_line = re.search(r"\*\*Dropped from earlier draft\*\*:\s*(.+)", text)
    dropped = {normalize_title(n.split("(")[0]) for n in re.split(r",\s*(?![^()]*\))", dropped_line.group(1))} if dropped_line else set()
    watch_line = re.search(r"\*\*Dubai watchlist\*\*[^:]*:\s*(.+)", text)
    watch = {normalize_title(n.split("(")[0]) for n in re.split(r",\s*(?![^()]*\))", watch_line.group(1))} if watch_line else set()

    for sec in sections(text, r"^### (\d+)\.\s+\*\*(.+?)\*\*\s*(.*)$", level=3):
        name = clean(sec.match.group(2))
        handle = clean(sec.match.group(3)).strip("()")
        key = normalize_title(name.split("/")[0])
        tier = _tier_for(text, sec.line)
        status = "active"
        meta: dict[str, Any] = {"tier": tier, "handle": handle}
        if any(key.startswith(k) or k.startswith(key) for k in locked_names):
            meta["locked"] = True
            meta["owns"] = next(v for k, v in locked_names.items() if key.startswith(k) or k.startswith(key))
        elif any(key.startswith(k) for k in dropped):
            status, meta["dropped"] = "killed", True
        if key in watch:
            meta["watchlist"] = True
        if "counterpoint" in sec.body.lower() and "what not to be" in sec.body.lower():
            status, meta["counterpoint"] = "rejected", True
        bullets = {k: clean(v) for k, v in bullet_fields(sec.body).items()}
        body = " ".join(f"{k.capitalize()}: {v}" for k, v in bullets.items()) or clean(sec.body)
        res.nodes.append(NodeRec("creator_ref", name, body=body, status=status,
                                 anchor="#" + slug(sec.heading), meta=meta))
    anti = find_table(text, "WHAT NOT TO SOUND LIKE")
    if anti:
        for line, cells in anti.rows:
            res.nodes.append(NodeRec("creator_ref", clean(cells[0]), body=f"{clean(cells[1])} — {clean(cells[2])}",
                                     status="rejected", anchor=f"#tier-4--what-not-to-sound-like-counterpoints:row-{line}",
                                     meta={"tier": "TIER 4 — WHAT NOT TO SOUND LIKE", "counterpoint": True}))
    return res


def _tier_for(text: str, line_no: int) -> str:
    tier = ""
    for i, line in enumerate(text.splitlines(), 1):
        if i > line_no:
            break
        if line.startswith("## TIER"):
            tier = clean(line.lstrip("#"))
    return tier


# ── 6. V2 35-hook bank ──

DAILY_FORMAT = "3-Daily Automated Video"


def parse_hook_bank_v2(text: str, source: str) -> ParseResult:
    res = ParseResult(source)
    spec = region(text, "FORMAT SPEC", level=2)
    res.nodes.append(NodeRec("format", DAILY_FORMAT, body=clean(spec)[:1200], status="active",
                             anchor="#format-spec-locked", meta={"cadence": "3 per day"}))
    for code in ("A4", "A5"):
        res.edges.append(EdgeRec(Ref("format", DAILY_FORMAT), _angle_ref(code), "derived_from",
                                 evidence="MASTER_ANGLES cadence: 3 automated daily videos (A4/A5)"))
    bank = region(text, "HOOK BANK — 35 HOOKS", level=2)
    for sec in sections(bank, r"^### ([A-Z' ]+?)\s+\S*\s*\(([^)]+)\)\s*$", level=3):
        vibe, colour = sec.match.group(1).strip().title(), sec.match.group(2)
        for num, hook in re.findall(r"^(\d+)\.\s+[\"“](.+?)[\"”]\s*$", sec.body, re.M):
            title = clean(hook)
            res.nodes.append(NodeRec("hook", title, anchor="#hook-bank--35-hooks-across-7-vibes",
                                     meta={"bank": "v2-35", "vibe": vibe, "colour": colour, "number": int(num)}))
            res.edges.append(EdgeRec(Ref("hook", title), Ref("format", DAILY_FORMAT), "exemplifies", evidence=vibe))
    if res.count("hook") != 35:
        res.warnings.append(f"expected 35 v2 hooks, found {res.count('hook')}")
    return res


# ── 7. Research_AJ index → story threads ──

_THREAD_STATUS = {"ideating": "new", "handoff-ready": "active", "in-production": "active",
                  "shipped": "produced", "parked": "saved", "archived": "killed"}
_CONTENT_PILLARS = ("People", "Founder", "Daily", "Social Exp", "Cross-pillar")


def _human_slug(folder: str) -> str:
    return re.sub(r"^\d+_", "", folder).replace("_", " ").strip().capitalize()


def parse_research_index(text: str, source: str, folders: dict[str, str], resolver: PillarResolver) -> ParseResult:
    """`folders` maps folder name (e.g. '03_npc_breaks_free') → concatenated markdown text of that folder."""
    res = ParseResult(source)
    table = find_table(text, "References")
    if table is None:
        res.warnings.append("Research_AJ references table not found")
        return res
    seen_folders: set[str] = set()
    last_folder = ""
    for line, cells in table.rows:
        num = clean(cells[0])
        link = re.search(r"\]\(\./([^/)]+)/?\)", cells[1]) if len(cells) > 1 else None
        if link:
            folder = link.group(1)
        elif "same source" in cells[1].lower() and last_folder:
            folder = last_folder
        else:
            res.warnings.append(f"Research_AJ row {num}: no folder link (skipped)")
            continue
        last_folder = folder
        concept_cell = cells[2] if len(cells) > 2 else ""
        bold = re.search(r"\*\*(.+?)\*\*", concept_cell)
        label = clean(bold.group(1)) if bold else _human_slug(folder)
        title = f"Thread {num} · {label}"
        status_tag = re.search(r"`([\w-]+)`", " | ".join(cells))
        pillar = next((clean(c) for c in cells if clean(c).split(" +")[0] in _CONTENT_PILLARS), "")
        notes = clean(cells[-1])
        res.nodes.append(NodeRec(
            "story_thread", title, body=notes, status=_THREAD_STATUS.get(status_tag.group(1) if status_tag else "", "new"),
            anchor=f"#references:row-{line}",
            meta={"thread_no": num, "folder": folder, "concept": clean(concept_cell), "content_pillar": pillar,
                  "research_status": status_tag.group(1) if status_tag else ""}))
        seen_folders.add(folder)
        _thread_edges(res, title, notes + " " + folders.get(folder, ""), resolver)
    for folder, body in sorted(folders.items()):
        if folder in seen_folders:
            continue
        num = folder.split("_")[0]
        title = f"Thread {num} · {_human_slug(folder)}"
        res.nodes.append(NodeRec("story_thread", title, body=first_paragraph(body)[:600], status="new",
                                 anchor=f"{folder}/", meta={"thread_no": num, "folder": folder, "not_in_index": True}))
        _thread_edges(res, title, body, resolver)
    return res


def _thread_edges(res: ParseResult, title: str, text: str, resolver: PillarResolver) -> None:
    for pillar, hits in resolver.scan(text).items():
        res.edges.append(EdgeRec(Ref("story_thread", title), Ref("pillar", pillar), "uses_psychology",
                                 weight=min(1.0, hits / 5), evidence=f"{hits} mentions in thread files"))
    low = text.lower()
    for villain in ("under-stimulation", "over-stimulation"):
        if villain in low:
            res.edges.append(EdgeRec(Ref("story_thread", title), Ref("enemy", villain.capitalize(), autocreate=True),
                                     "fights_enemy", evidence=f"Villain: {villain}"))


# ── 8. Motion scripts V2 series map ──

_ENEMY_MAP = {"instagram": "Instagram algorithm", "ticket": "Ticket platforms", "maps": "Maps apps"}


def parse_motion_scripts(text: str, source: str) -> ParseResult:
    res = ParseResult(source)
    for name in _ENEMY_MAP.values():
        res.nodes.append(NodeRec("enemy", name, status="active", anchor="#1-enemy-toolkit-build-once-in-srccompositionsmotionenemy-reuse-everywhere",
                                 meta={"face": 1}))
        res.edges.append(EdgeRec(Ref("enemy", name), Ref("enemy", _ENEMY_PAY), "derived_from",
                                 evidence="Face 1 — pay-to-play discovery"))
    series = find_table(text, "Series map")
    if series is None:
        res.warnings.append("motion series map table not found")
        return res
    bodies = {s.match.group(1): s for s in sections(text, r"^## Script (\d+)\b(.*)$", level=2)}
    c_no, c_title, c_person, c_emo, c_enemy, c_first = (series.col("#"), series.col("title"), series.col("person"),
                                                         series.col("emotion"), series.col("enemy"), series.col("produce"))
    for line, cells in series.rows:
        num, title = clean(cells[c_no]), clean(cells[c_title])
        sec = bodies.get(num)
        screen = []
        if sec:
            for table in iter_tables(sec.body):
                col = table.col("on-screen")
                if col is not None:
                    screen += [clean(r[col]) for _, r in table.rows if len(r) > col]
        persons = [p.strip() for p in re.split(r",|\+", clean(cells[c_person])) if p.strip()]
        res.nodes.append(NodeRec("script", title, body="\n".join(screen),
                                 anchor="#" + slug(sec.heading) if sec else f"#2-series-map:row-{line}",
                                 meta={"motion_no": num, "persons": persons, "emotion_arc": clean(cells[c_emo]),
                                       "enemy": clean(cells[c_enemy]), "produce_first": clean(cells[c_first]),
                                       "series": "motion-v2"}))
        s_ref = Ref("script", title)
        for person in persons:
            first = person.split()[0].lower()
            res.edges.append(EdgeRec(s_ref, Ref("persona", meta=("first_name", first)), "targets_persona",
                                     evidence=f"Person: {person}"))
        for emo in re.split(r"\s*→\s*", clean(cells[c_emo])):
            if emo:
                res.edges.append(EdgeRec(s_ref, Ref("emotion", emo.capitalize(), autocreate=True), "evokes_emotion",
                                         evidence=clean(cells[c_emo])))
        enemy = clean(cells[c_enemy]).lower()
        for key, name in _ENEMY_MAP.items():
            if key in enemy:
                res.edges.append(EdgeRec(s_ref, Ref("enemy", name), "fights_enemy", evidence=clean(cells[c_enemy])))
    return res


# ── 9. Founder episodes README ──

def parse_founder_episodes(text: str, source: str) -> ParseResult:
    res = ParseResult(source)
    for table in iter_tables(text):
        head = clean(table.header[0]).lower()
        if head not in ("ep", "x"):
            continue
        for line, cells in table.rows:
            code = clean(cells[0])
            prefix = "Ep" if head == "ep" else ""
            title = f"{prefix}{code} · {clean(cells[1])}"
            script = cells[2] if len(cells) > 2 else ""
            status = "active" if "✅" in script else "new"
            res.nodes.append(NodeRec("story_thread", title, body=clean(cells[3]) if len(cells) > 3 else "",
                                     status=status, anchor=f"#{slug(table.heading)}:row-{line}",
                                     meta={"track": "founder" if head == "ep" else "x-explainer",
                                           "episode": f"{prefix}{code}", "script": clean(script)}))
            if head == "ep":
                res.edges.append(EdgeRec(Ref("story_thread", title), _angle_ref("A7"), "derived_from",
                                         evidence="Founder episodes execute IG_FOUNDER_PLAYBOOK (A7 founder origin)"))
            else:
                res.edges.append(EdgeRec(Ref("story_thread", title), Ref("story_thread", meta=("thread_no", "09")),
                                         "derived_from", evidence="X-track from Research_AJ/09_founder_playbooks"))
    if res.count("story_thread") == 0:
        res.warnings.append("no founder episode tables found")
    return res


# ── 10. Produced scripts (vo-scripts.json) + picks/rejects ──

_STATUS_RANK = {"produced": 0, "rejected": 1, "saved": 2}
_STYLE_LETTER = {"A": "win95", "B": "found", "C": "cream", "D": "specimen", "E": "heat", "F": "particle", "G": "maxtype"}


def concept_for_vo_key(key: str) -> str:
    if key.isdigit():
        return f"c{key}"
    if key.startswith("vox2-"):
        return "c" + key.split("-", 1)[1]
    return {"explainer": "chow", "showreel": "csr", "vox-myth-monday": "cmon"}.get(key, key)


def vo_key_for_concept(concept: str) -> str:
    rest = concept[1:]
    if rest.isdigit():
        return rest
    return {"how": "explainer", "sr": "showreel", "mon": "vox-myth-monday"}.get(rest, f"vox2-{rest}")


def parse_concepts(board_html: str) -> dict[str, dict]:
    out = {}
    for m in re.finditer(r"(\w+): \{ code: '([^']*)', name: '(.*?)', idea: '(.*?)' \}", board_html):
        out[m.group(1)] = {"code": m.group(2), "name": clean(m.group(3)), "idea": clean(m.group(4))}
    return out


def parse_picks(skill_text: str, memory_text: str) -> set[str]:
    """Hook keys Arpit kept, e.g. {'02A', 'explainerA'} from the wmv-hooks skill + memory note."""
    picks: set[str] = set()
    kept = region(skill_text, "What the client (Arpit) actually picks", level=2).split("Rejected")[0]
    for num, letter in re.findall(r"^- (\d{2}|Explainer) ?([A-E])\b", kept, re.M | re.I):
        picks.add(_hook_key(num, letter))
    round3 = re.search(r"picks now (.+?)(?:\. Built|\n)", memory_text)
    if round3:
        segment = re.sub(r"\([^)]*\)", "", round3.group(1))
        for num, letter in re.findall(r"\b(\d{2}|explainer) ?([A-E])\b", segment, re.I):
            picks.add(_hook_key(num, letter))
    round2 = re.search(r"round 2[^\n]*?kept ([^(\n]+?)\s*\(", memory_text, re.I)
    if round2:
        for num, letters in re.findall(r"\b(\d{2}|explainer) ?([a-e](?:\+[a-e])*)\b", round2.group(1), re.I):
            for letter in letters.split("+"):
                picks.add(_hook_key(num, letter))
    return picks


def _hook_key(num: str, letter: str) -> str:
    return f"{num.lower()}{letter.upper()}"


def parse_rejects(skill_text: str) -> list[str]:
    m = re.search(r"^Rejected[^:]*:\s*(.+)$", skill_text, re.M)
    if not m:
        return []
    return [q.strip() for q in quoted(m.group(1).replace("'", "’").replace("’", "'"))]


def _matches_reject(phrase: str, hook: str) -> bool:
    parts = [normalize_title(p) for p in re.split(r"\.\.\.|…", phrase) if normalize_title(p)]
    text = normalize_title(hook)
    if not parts or not text.startswith(parts[0]):
        return False
    pos = 0
    for part in parts:
        pos = text.find(part, pos)
        if pos < 0:
            return False
        pos += len(part)
    return True


def parse_vo_scripts(data: dict, source: str, concepts: dict[str, dict], picks: set[str],
                     rejects: list[str], skill_source: str) -> ParseResult:
    res = ParseResult(source)
    videos = data.get("videos", {})
    matched_rejects: set[str] = set()
    for key, video in videos.items():
        concept = concept_for_vo_key(key)
        info = concepts.get(concept, {})
        title = info.get("name") or key
        lines = [clean(l.get("text", "")) for l in video.get("lines", [])]
        res.nodes.append(NodeRec("script", title, body="\n".join(lines), status="produced",
                                 anchor=f"$.videos.{key}",
                                 meta={"vo_key": key, "concept": concept, "dir": video.get("dir"),
                                       "voice": video.get("voice"), "idea": info.get("idea", ""),
                                       "line_count": len(lines), "word_count": sum(len(l.split()) for l in lines)}))
        s_ref = Ref("script", title)
        for letter, hook in sorted(video.get("hooks", {}).items()):
            text = " ".join(clean(l.get("text", "")) for l in hook.get("lines", [])).strip()
            if not text:
                continue
            hook_key = _hook_key(key, letter)
            reject = next((r for r in rejects if _matches_reject(r, text)), None)
            picked = hook_key in picks
            status = "saved" if picked else "rejected" if reject else "produced"
            existing = next((n for n in res.nodes if n.type == "hook" and normalize_title(n.title) == normalize_title(text)), None)
            if existing:  # the same line reused as a pre-roll on another video
                existing.meta["hook_keys"].append(hook_key)
                if _STATUS_RANK[status] > _STATUS_RANK[existing.status or "produced"]:
                    existing.status = status
            else:
                res.nodes.append(NodeRec("hook", text, status=status, anchor=f"$.videos.{key}.hooks.{letter}",
                                         meta={"hook_key": hook_key, "hook_keys": [hook_key], "format": hook.get("format"),
                                               "round": hook.get("round"), "slabs": [s[0] for s in hook.get("slabs", [])],
                                               "visual": hook.get("visual", ""), "bank": "vo-scripts"}))
            h_ref = Ref("hook", text)
            res.edges.append(EdgeRec(h_ref, s_ref, "derived_from", evidence=f"pre-roll {letter} of {key}"))
            if picked:
                res.edges.append(EdgeRec(s_ref, h_ref, "picked", evidence="Arpit kept this hook"))
                res.feedback.append(FeedbackRec(h_ref, "picked", "client_pick", notes=hook_key))
            elif reject:
                matched_rejects.add(reject)
                res.edges.append(EdgeRec(s_ref, h_ref, "rejected", evidence=f"wmv-hooks rejected list: {reject}"))
                res.feedback.append(FeedbackRec(h_ref, "rejected", "client_reject", notes=reject))
            style_letter = re.match(r"([A-G]) ·", str(hook.get("style", "")))
            if style_letter:
                res.edges.append(EdgeRec(h_ref, Ref("style", meta=("id", _STYLE_LETTER[style_letter.group(1)])),
                                         "rendered_in", evidence=hook["style"]))
    for phrase in rejects:
        if phrase in matched_rejects:
            continue
        title = clean(phrase).rstrip(".… ")
        res.nodes.append(NodeRec("hook", title, status="rejected", source=skill_source, anchor="#1-what-the-client-arpit-actually-picks--the-target",
                                 meta={"bank": "wmv-hooks-rejected"}))
        res.feedback.append(FeedbackRec(Ref("hook", title), "rejected", "client_reject", notes=phrase))
    if len(videos) < 13:
        res.warnings.append(f"expected 13 vo-scripts videos, found {len(videos)}")
    return res


# ── 11. Styles ──

def parse_styles(styles_yaml: str, source: str) -> ParseResult:
    res = ParseResult(source)
    data = yaml.safe_load(styles_yaml) or {}
    for style in data.get("styles", []):
        res.nodes.append(NodeRec(
            "style", style["name"], body=f"{style.get('description', '')}\n\nRecipe: {style.get('recipe', '')}",
            status="active", anchor=f"#{style['id']}",
            meta={"id": style["id"], "sub": style.get("sub", ""), "mood_tags": style.get("mood_tags", []),
                  "beat_affinities": style.get("beat_affinities", []), "recipe": style.get("recipe", ""),
                  "examples": [e["file"] for e in style.get("examples", [])]}))
        st_ref = Ref("style", style["name"])
        for ex in style.get("examples", []):
            concept = ex.get("concept", "")
            res.edges.append(EdgeRec(Ref("script", meta=("concept", concept)), st_ref, "rendered_in",
                                     evidence=f"{ex.get('kind')}: {ex['file']}"))
            if ex.get("kind") == "hook" and ex.get("hook"):
                hook_key = _hook_key(vo_key_for_concept(concept), ex["hook"])
                res.edges.append(EdgeRec(Ref("hook", meta=("hook_keys", hook_key)), st_ref, "rendered_in",
                                         evidence=ex["file"]))
    if res.count("style") != 17:
        res.warnings.append(f"expected 17 styles, found {res.count('style')}")
    return res


# ── Emotion canonicalisation ──
# The sources name ~73 emotions (pillar trigger/resolution lines, persona triggers, script arcs),
# many of them near-duplicates or halves of "Anxiety / Dread". Ingest folds them into these
# canonical emotions; the five MASTER_ANGLES weights are kept as priors for idea discovery.

EMOTION_PRIORS: dict[str, float] = {"Relief": 0.30, "Belonging": 0.25, "Curiosity": 0.20, "FOMO": 0.15,
                                    "Identity": 0.10}
CANONICAL_EMOTIONS: dict[str, tuple[str, ...]] = {
    "Relief": ("ease", "comfort", "simplicity", "satisfaction", "closure"),
    "Belonging": ("community", "warmth", "affection", "attachment", "loyalty", "gratitude", "appreciation"),
    "Curiosity": ("intrigue", "nagging curiosity", "discovery", "surprise", "tension", "desire"),
    "FOMO": ("fear of missing out", "urgency", "pressure", "regret", "can't go back", "longing", "restlessness",
             "dissatisfaction", "pain"),
    "Identity": ("pride", "self-expression", "self-image alignment", "aspiration", "achievement", "empowerment",
                 "autonomy", "independence", "self-direction", "personalization", "personalisation", "preference",
                 "ownership", "investment"),
    "Anxiety": ("dread", "uncertainty", "self-doubt", "overwhelm", "paralysis"),
    "Nostalgia": ("warm memory",),
    "Anticipation": ("excitement", "momentum"),
    "Humour": ("humor", "delight", "fun"),
    "Confidence": ("trust", "security", "protection", "deference", "dependence", "habit", "confidence in decisions",
                   "decisiveness"),
    "Permission": (),
    "Value": ("good deal feeling",),
    "Clarity": ("reframing",),
    "Recognition": ("relatability",),
}
_EMOTION_ALIASES: dict[str, str] = {
    normalize_title(alias): canon
    for canon, aliases in CANONICAL_EMOTIONS.items() for alias in (canon, *aliases)
}


def canonical_emotion(title: str) -> str:
    """Fold an emotion label onto its canonical name; unknown labels pass through unchanged."""
    return _EMOTION_ALIASES.get(normalize_title(title), title)


def canonicalize_emotions(db: WMVDB) -> dict:
    """Merge every non-canonical emotion node into its canonical node (edges + feedback rewired).

    Idempotent: a second run finds nothing to merge and rewrites the same meta.
    """
    merged = 0
    for row in db.conn.execute("SELECT id, title FROM nodes WHERE type='emotion'").fetchall():
        canon = canonical_emotion(row["title"])
        if normalize_title(canon) == normalize_title(row["title"]):
            continue
        target = db.upsert_node("emotion", canon, status="active", commit=False)
        for edge in db.conn.execute("SELECT * FROM edges WHERE src=? OR dst=?", (row["id"], row["id"])).fetchall():
            src = target if edge["src"] == row["id"] else edge["src"]
            dst = target if edge["dst"] == row["id"] else edge["dst"]
            evidence = edge["evidence"] if edge["evidence"] else None
            evidence = f"{evidence} [{row['title']}]" if evidence and row["title"] not in evidence else (
                evidence or f"[{row['title']}]")
            existing = db.conn.execute("SELECT weight FROM edges WHERE src=? AND dst=? AND type=?",
                                       (src, dst, edge["type"])).fetchone()
            weight = max(edge["weight"], existing["weight"]) if existing else edge["weight"]
            db.upsert_edge(src, dst, edge["type"], weight=weight, evidence=evidence, commit=False)
        db.conn.execute("UPDATE OR IGNORE feedback SET target=? WHERE target=? AND target_kind='node'",
                        (target, row["id"]))
        db.conn.execute("DELETE FROM feedback WHERE target=? AND target_kind='node'", (row["id"],))
        db.conn.execute("DELETE FROM edges WHERE src=? OR dst=?", (row["id"], row["id"]))
        db.conn.execute("DELETE FROM nodes WHERE id=?", (row["id"],))
        merged += 1
    canonical = 0
    for canon, aliases in CANONICAL_EMOTIONS.items():
        if db.find_node("emotion", canon) is None:
            continue
        meta: dict[str, Any] = {"canonical": True, "aliases": sorted(aliases)}
        if canon in EMOTION_PRIORS:
            meta["weight"] = EMOTION_PRIORS[canon]
        db.upsert_node("emotion", canon, status="active", meta=meta, commit=False)
        canonical += 1
    db.conn.commit()
    total = db.conn.execute("SELECT COUNT(*) FROM nodes WHERE type='emotion'").fetchone()[0]
    return {"merged": merged, "canonical": canonical, "emotions": total}


# ── Loader ──

@dataclass
class Sources:
    marketing_root: Path = field(default_factory=lambda: config.MARKETING_ROOT)
    hyperframes_root: Path = field(default_factory=lambda: config.HYPERFRAMES_ROOT)
    skills_root: Path = field(default_factory=lambda: config.SKILLS_ROOT)
    memory_file: Path = field(default_factory=lambda: config.MEMORY_FILE)
    styles_yaml: Path = field(default_factory=lambda: config.STYLES_YAML)

    def label(self, path: Path) -> str:
        roots = (("marketing", self.marketing_root), ("hyperframes", self.hyperframes_root),
                 ("skills", self.skills_root), ("memory", self.memory_file.parent),
                 ("reels_kg", self.styles_yaml.parent))
        for name, root in roots:
            try:
                return f"{name}:{path.resolve().relative_to(root.resolve())}"
            except ValueError:
                continue
        return str(path)


V1_FRAMEWORK = "raw_content/assets_Marketing/Content_Marketing_V1/WMV_Psychology_Marketing_Framework.md"
V2_DIR = "raw_content/assets_Marketing/Content_Marketing_V2"
RESEARCH_DIR = "raw_content/assets_Marketing/Research_AJ"


def _glob_one(directory: Path, pattern: str) -> Path | None:
    matches = sorted(directory.glob(pattern))
    return matches[0] if matches else None


def parse_all(src: Sources) -> list[ParseResult]:
    """Run every parser over the real files. Missing files become warnings, not crashes."""
    results: list[ParseResult] = []
    missing: list[str] = []

    def read(path: Path | None) -> str | None:
        if path is None or not path.exists():
            missing.append(str(path))
            return None
        return path.read_text(encoding="utf-8")

    mk = src.marketing_root
    framework_path = mk / V1_FRAMEWORK
    framework_text = read(framework_path)
    if framework_text is None:
        resolver = PillarResolver([])
    else:
        framework = parse_framework(framework_text, src.label(framework_path))
        results.append(framework)
        resolver = framework_resolver(framework)

    angles_path = mk / "strategy/MASTER_ANGLES.md"
    if (t := read(angles_path)) is not None:
        results.append(parse_angles(t, src.label(angles_path), resolver))

    v2 = mk / V2_DIR
    for pattern, fn in (("REF_01*.md", lambda t, s: parse_personas(t, s, resolver)),
                        ("REF_03*.md", parse_emotions),
                        ("REF_02*.md", parse_tone_refs),
                        ("V2_3DAILY_AUTOMATION_TEMPLATE*.md", parse_hook_bank_v2),
                        ("V2_MISMATCH_MAP*.md", parse_emotion_weights)):
        path = _glob_one(v2, pattern)
        if (t := read(path)) is not None:
            results.append(fn(t, src.label(path)))  # type: ignore[arg-type]

    research = mk / RESEARCH_DIR
    index_path = research / "INDEX.md"
    if (t := read(index_path)) is not None:
        folders = {
            d.name: "\n\n".join(p.read_text(encoding="utf-8", errors="replace") for p in sorted(d.rglob("*.md")))
            for d in sorted(research.iterdir()) if d.is_dir() and re.match(r"\d{2}_", d.name)
        }
        results.append(parse_research_index(t, src.label(index_path), folders, resolver))

    motion_path = mk / "content/motion-graphics/MOTION_SCRIPTS_V2.md"
    if (t := read(motion_path)) is not None:
        results.append(parse_motion_scripts(t, src.label(motion_path)))

    founder_path = mk / "content/founder-episodes/README.md"
    if (t := read(founder_path)) is not None:
        results.append(parse_founder_episodes(t, src.label(founder_path)))

    vo_path = src.hyperframes_root / "videos/_series/vo-scripts.json"
    board_path = src.hyperframes_root / "videos/renders/vox2/web/index.html"
    skill_path = src.skills_root / "wmv-hooks/SKILL.md"
    vo_text, board, skill = read(vo_path), read(board_path), read(skill_path)
    memory = read(src.memory_file) or ""
    if vo_text is not None:
        results.append(parse_vo_scripts(
            json.loads(vo_text), src.label(vo_path), parse_concepts(board or ""),
            parse_picks(skill or "", memory), parse_rejects(skill or ""),
            src.label(skill_path)))

    if (t := read(src.styles_yaml)) is not None:
        results.append(parse_styles(t, src.label(src.styles_yaml)))

    if missing:
        results.append(ParseResult("missing-files", warnings=[f"missing source: {m}" for m in missing]))
    return results


class Loader:
    def __init__(self, db: WMVDB):
        self.db = db
        self.warnings: list[str] = []

    def resolve(self, ref: Ref, source: str) -> list[int]:
        if ref.title:
            title = canonical_emotion(ref.title) if ref.type == "emotion" else ref.title
            row = self.db.find_node(ref.type, title)
            if row:
                return [row["id"]]
            if ref.autocreate:
                return [self.db.upsert_node(ref.type, title, status="new", source_file=source,
                                            meta={"autocreated": True}, commit=False)]
            return []
        if ref.meta:
            rows = self.db.find_nodes_by_meta(ref.type, *ref.meta)
            active = [r for r in rows if r["status"] == "active"]
            return [r["id"] for r in (active or rows)]
        return []

    def load(self, results: list[ParseResult]) -> None:
        for res in results:
            for node in res.nodes:
                title = canonical_emotion(node.title) if node.type == "emotion" else node.title
                self.db.upsert_node(node.type, title, body=node.body, status=node.status,
                                    source_file=node.source or res.source, source_anchor=node.anchor,
                                    meta=node.meta, commit=False)
        self.db.conn.commit()
        for res in results:
            self.warnings.extend(f"{res.source}: {w}" for w in res.warnings)
            for edge in res.edges:
                srcs, dsts = self.resolve(edge.src, res.source), self.resolve(edge.dst, res.source)
                if not srcs or not dsts:
                    missing = edge.src if not srcs else edge.dst
                    self.warnings.append(f"{res.source}: unresolved {edge.type} endpoint {missing.type}:"
                                         f"{missing.title or missing.meta}")
                    continue
                for s in srcs:
                    for d in dsts:
                        self.db.upsert_edge(s, d, edge.type, edge.weight, edge.evidence, commit=False)
            for fb in res.feedback:
                for target in self.resolve(fb.target, res.source):
                    self.db.add_feedback(target, fb.action, fb.reason_tag, fb.notes, source=res.source, commit=False)
        self.db.conn.commit()


_KILL_RULES = (
    (re.compile(r"\bAI\b|AI-powered"), "ai-powered"),
    (re.compile(r"\bdownload", re.I), "download the app"),
)


def apply_kill_rules(db: WMVDB) -> int:
    """KILL gating: hooks that break a KILL-table rule become status=killed with a `kills` edge."""
    killers = {}
    for row in db.conn.execute("SELECT id, norm_title FROM nodes WHERE json_extract(meta_json,'$.kill_list')=1"):
        for _, needle in _KILL_RULES:
            if needle in row["norm_title"]:
                killers[needle] = row["id"]
    killed = 0
    for hook in db.conn.execute("SELECT id, title, status FROM nodes WHERE type='hook'").fetchall():
        for pattern, needle in _KILL_RULES:
            if needle in killers and pattern.search(hook["title"]) and killers[needle] != hook["id"]:
                if hook["status"] not in ("killed", "rejected"):
                    db.set_status(hook["id"], "killed", commit=False)
                db.upsert_edge(killers[needle], hook["id"], "kills", evidence=f"KILL rule: {needle}", commit=False)
                killed += 1
                break
    db.conn.commit()
    return killed


def ingest_all(db: WMVDB, sources: Sources | None = None) -> dict:
    db.migrate()
    results = parse_all(sources or Sources())
    loader = Loader(db)
    loader.load(results)
    emotions = canonicalize_emotions(db)
    killed = apply_kill_rules(db)
    return {
        "emotions": emotions,
        "parsed": {r.source: {t: r.count(t) for t in sorted({n.type for n in r.nodes})} for r in results},
        "kill_gated_hooks": killed,
        "warnings": loader.warnings,
        "stats": db.stats(),
    }
