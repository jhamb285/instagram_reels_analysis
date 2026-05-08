from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl


class ReelStatus(str, Enum):
    PENDING = "pending"
    DOWNLOADED = "downloaded"
    ANALYZED = "analyzed"
    EXTRACTED = "extracted"
    FAILED = "failed"


ContentEntityType = Literal[
    "topic",
    "person",
    "product",
    "location",
    "technique",
    "aesthetic",
    "object",
    "music_genre",
    "text_overlay",
]

StrategyEntityType = Literal[
    "hook_pattern",
    "cta_type",
    "pacing_style",
    "narrative_arc",
    "audience_segment",
    "content_format",
    "engagement_signal",
]

EntityType = ContentEntityType | StrategyEntityType

EdgeType = Literal[
    "features",
    "uses_strategy",
    "co_occurs",
    "similar_to",
    "related_to",
    "targets",
]

SourceTargetType = Literal["reel", "entity", "brain_node"]


class ReelInput(BaseModel):
    url: str
    shortcode: str = ""

    def model_post_init(self, __context: object) -> None:
        if not self.shortcode:
            import re
            match = re.search(r"/(?:reel|p)/([A-Za-z0-9_-]+)", self.url)
            if match:
                self.shortcode = match.group(1)


class Categorization(BaseModel):
    content_category: str = ""
    hook_description: str = ""
    hook_rating: int = 0
    text_overlays: list[str] = Field(default_factory=list)
    has_face: bool = False
    has_call_to_action: bool = False
    estimated_duration_seconds: float = 0
    visual_quality: int = 0
    pacing: str = ""
    target_audience: str = ""


class AnalysisSection(BaseModel):
    text: str
    tokens: int = 0
    seconds: float = 0.0


class AnalysisResult(BaseModel):
    video_name: str
    display_name: str = ""
    video_path: str = ""
    post_type: str = "reel"
    duration_seconds: float = 0.0
    image_count: int = 0
    generated_at: str = ""
    categorization: Categorization = Field(default_factory=Categorization)
    sections: dict[str, AnalysisSection] = Field(default_factory=dict)
    hook_text: str = ""
    total_tokens: int = 0
    total_seconds: float = 0.0


class ExtractedEntity(BaseModel):
    name: str
    entity_type: str
    properties: dict = Field(default_factory=dict)
    confidence: float = 1.0


class ExtractedRelationship(BaseModel):
    source_entity: str
    target_entity: str
    edge_type: str
    context: str = ""


class KnowledgeGraphOutput(BaseModel):
    entities: list[ExtractedEntity] = Field(default_factory=list)
    relationships: list[ExtractedRelationship] = Field(default_factory=list)
