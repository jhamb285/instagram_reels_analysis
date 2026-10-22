"""Canonical groups for the "how the reel works" entities that reels-kg extracts.

reels-kg names every hook, beat, CTA and format in free text, so 60 reels produced 223 `structure` and
27 `format` nodes, most used once. These rules fold them into ~16 structure groups and ~10 reel formats.
They are plain keyword rules (no LLM), so the server's reel importer applies them to every new reel.

The entity_type decides the kind (story shape, hook, attention, CTA); the first matching rule within that
kind picks the group. Pacing and duration become tags on the reel; empty CTAs and generic format words are
dropped; anything no rule matches stays its own node, marked unsorted, for review on the clean-up page.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

STORY_SHAPE = "story_shape"
HOOK = "hook"
ATTENTION = "attention"
CTA = "cta"
REEL_FORMAT = "reel_format"

KIND_LABELS = {STORY_SHAPE: "Story shape", HOOK: "Hook", ATTENTION: "Attention", CTA: "Call to action",
               REEL_FORMAT: "Reel format"}
TAG_ENTITY_TYPES = {"pacing_style": "pacing_tags"}  # entity_type → reel meta key (a list of names)
STRUCTURE_ENTITY_TYPES = {
    "content_formula": STORY_SHAPE, "narrative_arc": STORY_SHAPE, "hook_type": HOOK, "hook_pattern": HOOK,
    "retention_mechanic": ATTENTION, "virality_trigger": ATTENTION, "cta_type": CTA,
}


@dataclass(frozen=True)
class Group:
    title: str
    kind: str
    definition: str
    pattern: str  # regex on the lowercased entity name
    for_ideas: bool = True  # formats only: idea discovery skips formats WMV doesn't make (faceless brand)

    def matches(self, name: str) -> bool:
        return re.search(self.pattern, name) is not None


STRUCTURE_GROUPS: tuple[Group, ...] = (
    # Story shapes: the order of beats across the whole reel. Order matters: first match wins.
    Group("News or trend roundup", STORY_SHAPE,
          "What's new or what's coming: news, trends, predictions or research findings, one after another.",
          r"news|trend|prediction|industry_overview|valuation|research claim|findings"),
    Group("Step-by-step tutorial", STORY_SHAPE,
          "Teach one thing in order: setup, steps, result. The viewer can follow along.",
          r"\bsteps?\b|step-by-step|\d+-step|how to|how it works|tutorial|instructional|installation|guide\b|"
          r"command demo"),
    Group("Explainer or framework", STORY_SHAPE,
          "Explain an idea or a named framework, with examples and a takeaway.",
          r"misconception|conceptual|myth|thesis|theory|reframing|educational|explainer|new framework"),
    Group("Numbered list or ranking", STORY_SHAPE,
          "A promise of N items, then each item in turn (tips, tools, picks, a tier list), then a CTA.",
          r"numbered|number|\b\d+\b|list|tier|tips|rank|tool showcase|tracks"),
    Group("Problem → solution", STORY_SHAPE,
          "Name a pain the viewer feels, make it sting, then show the fix.",
          r"problem|pain|solution|agitation"),
    Group("Story, skit or montage", STORY_SHAPE,
          "Entertainment first: a story, a comic setup with payoffs, or a montage cut to music.",
          r"story|comedic|three-act|premise|payoffs|cliffhanger|montage|fake news|warmth|world-building|observation"),
    Group("Bold claim → proof", STORY_SHAPE,
          "Open on a strong claim, then prove it with a demo, data or examples.",
          r"claim|controvers|demo|disrupt|feature|reveal|link share|framework|explain|rule|authority"),
    # Hooks: how the first 1–3 seconds grab attention.
    Group("Visual pattern interrupt", HOOK,
          "Something unexpected on screen breaks the scroll: a cut, a split screen, a meme, a chyron.",
          r"pattern.interrupt|visual shock|split|meme|chyron|layout|thumb"),
    Group("Curiosity gap or open loop", HOOK,
          "Hold back the answer so the viewer stays to find out.",
          r"curiosity|open.loop|tease|empty .*list|blank list|35-slot"),
    Group("Question or direct address", HOOK,
          "Talk straight to the viewer or ask them something.",
          r"question|direct.address|instead ask|viewer"),
    Group("Number or stat", HOOK,
          "Lead with a number or a statistic.",
          r"statistic|number|\bstat\b|data"),
    Group("Story or reveal opener", HOOK,
          "Start mid-story or with a reveal of how something was made.",
          r"story|reveal|workflow|analogy"),
    Group("Bold or contrarian claim", HOOK,
          "Open with a strong, surprising or contrarian statement.",
          r"bold|claim|contrar|contrasting|controvers|prediction|absolute"),
    # Attention: what keeps people watching and makes them share.
    Group("Share trigger", ATTENTION,
          "Why people send or save it: it's useful, it says something about who they are, it's funny or it sparks debate.",
          r"."),
    Group("Keeps them watching", ATTENTION,
          "Beats that hold attention mid-reel: new info, a visual change, an emotional shift, a payoff.",
          r"."),
    # Calls to action.
    Group("Call to action", CTA,
          "What the reel asks the viewer to do: comment, follow, save or tap the link.",
          r"comment|follow|save|link|cta|call to action"),
)

# Retention beats that are really hook moves land in the hook groups, so "bold claim" means one thing.
_ATTENTION_AS_HOOK = r"^(bold claim|contrarian take|contrasting view|curiosity gap|direct address|question|story|" \
                     r"story opening|visual shock)$|open.loop|pattern.interrupt"
_ATTENTION_GROUP = {"retention_mechanic": "Keeps them watching", "virality_trigger": "Share trigger"}

FORMAT_GROUPS: tuple[Group, ...] = (
    Group("Tweet screenshot", REEL_FORMAT, "A tweet or post shown as a screenshot.", r"tweet", for_ideas=False),
    Group("Carousel", REEL_FORMAT, "A swipeable set of images or text slides.", r"carousel"),
    Group("AI animation", REEL_FORMAT, "Animated with AI-generated visuals.", r"\bai animation", for_ideas=False),
    Group("Green screen", REEL_FORMAT, "Creator in front of a background image or composite.",
          r"green screen|composite", for_ideas=False),
    Group("Talking head", REEL_FORMAT, "A person talking to camera, with or without cutaways and text cards.",
          r"talking head|selfie|\byap\b|direct-to-camera", for_ideas=False),
    Group("Split screen", REEL_FORMAT, "Two things on screen at once, side by side or stacked.", r"split"),
    Group("Listicle", REEL_FORMAT, "A list or tier list built on screen item by item.", r"listicle|tier list"),
    Group("Infographic or text on screen", REEL_FORMAT, "Text, charts or graphics carry the message.",
          r"infographic|text-only|text card|text-heavy"),
    Group("B-roll montage", REEL_FORMAT, "Footage cut together over music or voiceover.", r"b-roll|montage"),
    Group("Essay voiceover", REEL_FORMAT, "A spoken essay over visuals.", r"essay", for_ideas=False),
)
FORMAT_TAGS = {"duration_tags": r"long \(60s\+\)|under \d+ seconds|micro format"}
FORMAT_DROP = r"^(mp4 video|viral video|instagram reel|video)$"
CTA_DROP = r"^(no cta|none|no call to action)$"

# MASTER_ANGLES KEEP-list rows that the old importer filed as formats or ideas: they are work items.
WORK_ITEM_TITLES = ("Founder vlog #1 script + anti-cringe ramp",
                    "3-daily automated video engine + daily-carousel tooling")


@dataclass(frozen=True)
class Placement:
    """Where one reels-kg entity goes: a group node, a tag on the reel, dropped, or left unsorted."""
    group: Group | None = None
    tag: tuple[str, str] | None = None  # (reel meta key, value)
    drop: bool = False

    @property
    def unsorted(self) -> bool:
        return self.group is None and self.tag is None and not self.drop


def _first(groups: tuple[Group, ...], kind: str, name: str) -> Group | None:
    return next((g for g in groups if g.kind == kind and g.matches(name)), None)


def place_structure(name: str, entity_type: str | None) -> Placement:
    text = name.strip().lower().replace("_", " ")
    if entity_type in TAG_ENTITY_TYPES:
        return Placement(tag=(TAG_ENTITY_TYPES[entity_type], name.strip()))
    kind = STRUCTURE_ENTITY_TYPES.get(entity_type or "")
    if kind is None:
        return Placement()
    if kind == CTA and re.search(CTA_DROP, text):
        return Placement(drop=True)
    if kind == ATTENTION and entity_type == "retention_mechanic" and re.search(_ATTENTION_AS_HOOK, text):
        kind = HOOK
    if kind == ATTENTION:  # every attention beat has a home: retention → watching, virality → sharing
        return Placement(group=next(g for g in STRUCTURE_GROUPS if g.title == _ATTENTION_GROUP[entity_type]))
    return Placement(group=_first(STRUCTURE_GROUPS, kind, text))


def place_format(name: str) -> Placement:
    text = name.strip().lower()
    if re.search(FORMAT_DROP, text):
        return Placement(drop=True)
    for key, pattern in FORMAT_TAGS.items():
        if re.search(pattern, text):
            return Placement(tag=(key, name.strip()))
    return Placement(group=_first(FORMAT_GROUPS, REEL_FORMAT, text))


def place(node_type: str, name: str, entity_type: str | None) -> Placement:
    return place_format(name) if node_type == "format" else place_structure(name, entity_type)


def group_meta(group: Group) -> dict:
    meta = {"group": True, "kind": group.kind, "kind_label": KIND_LABELS[group.kind], "from_reels": True}
    if group.kind == REEL_FORMAT:
        meta["for_ideas"] = group.for_ideas
    return meta
