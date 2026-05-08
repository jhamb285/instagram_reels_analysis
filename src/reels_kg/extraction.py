from __future__ import annotations

import json
import re

from Levenshtein import distance as levenshtein_distance

from . import prompts
from .api_client import GoogleAIClient
from .models import (
    AnalysisResult,
    ExtractedEntity,
    ExtractedRelationship,
    KnowledgeGraphOutput,
)

VALID_ENTITY_TYPES = {
    "topic", "subtopic", "person", "product", "service", "tool", "platform",
    "location", "technique", "aesthetic", "object", "music_genre",
    "text_overlay", "hook_pattern", "hook_type", "cta_type", "pacing_style",
    "narrative_arc", "audience_segment", "content_format", "engagement_signal",
    "content_formula", "virality_trigger", "content_gap", "niche",
    "usp", "retention_mechanic", "content_pillar",
}

VALID_EDGE_TYPES = {
    "co_occurs", "similar_to", "part_of", "leads_to", "contrasts_with",
    "features", "uses_strategy", "related_to", "targets",
}

STRIP_ARTICLES = re.compile(r"^(the|a|an)\s+", re.IGNORECASE)


def normalize_entity_name(name: str) -> str:
    name = name.lower().strip()
    name = STRIP_ARTICLES.sub("", name)
    name = re.sub(r"\s+", " ", name)
    return name.strip()


def _build_analysis_text(result: AnalysisResult) -> str:
    parts: list[str] = []
    reel_keys = ("categorize", "content_dna", "temporal", "quality", "audit", "transcript", "audio_describe", "audio_strategy")
    carousel_keys = ("categorize", "content_dna", "carousel_structure", "carousel_visual", "audit")
    keys = carousel_keys if result.post_type == "carousel" else reel_keys
    for key in keys:
        section = result.sections.get(key)
        if section:
            parts.append(f"### {key.upper()}\n{section.text}")
    return "\n\n".join(parts)


def extract_knowledge_graph(
    client: GoogleAIClient,
    result: AnalysisResult,
) -> KnowledgeGraphOutput:
    analysis_text = _build_analysis_text(result)
    category = result.categorization.content_category or "unknown"

    prompt = prompts.KNOWLEDGE_GRAPH_EXTRACT.format(
        analysis_text=analysis_text,
        display_name=result.display_name,
        post_type=result.post_type,
        duration=result.duration_seconds,
        image_count=result.image_count,
        category=category,
    )

    raw = client.analyze_text(prompt, max_tokens=8192, disable_thinking=True)

    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if not m:
        return KnowledgeGraphOutput()

    try:
        data = json.loads(m.group())
    except json.JSONDecodeError:
        return KnowledgeGraphOutput()

    entities: list[ExtractedEntity] = []
    for e in data.get("entities", []):
        entity_type = e.get("entity_type", "")
        if entity_type not in VALID_ENTITY_TYPES:
            continue
        entities.append(ExtractedEntity(
            name=normalize_entity_name(e.get("name", "")),
            entity_type=entity_type,
            properties=e.get("properties", {}),
            confidence=min(max(float(e.get("confidence", 0.8)), 0.0), 1.0),
        ))

    relationships: list[ExtractedRelationship] = []
    for r in data.get("relationships", []):
        edge_type = r.get("edge_type", "")
        if edge_type not in VALID_EDGE_TYPES:
            continue
        relationships.append(ExtractedRelationship(
            source_entity=normalize_entity_name(r.get("source_entity", "")),
            target_entity=normalize_entity_name(r.get("target_entity", "")),
            edge_type=edge_type,
            context=r.get("context", ""),
        ))

    entities = deduplicate_entities(entities)

    return KnowledgeGraphOutput(entities=entities, relationships=relationships)


def deduplicate_entities(entities: list[ExtractedEntity]) -> list[ExtractedEntity]:
    result: list[ExtractedEntity] = []
    for entity in entities:
        if not entity.name:
            continue
        merged = False
        for existing in result:
            if existing.entity_type != entity.entity_type:
                continue
            if levenshtein_distance(existing.name, entity.name) <= 2:
                existing.confidence = max(existing.confidence, entity.confidence)
                existing.properties.update(entity.properties)
                merged = True
                break
        if not merged:
            result.append(entity)
    return result
