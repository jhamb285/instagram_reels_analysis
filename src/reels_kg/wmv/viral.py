"""Viral finder scoring: which of a creator's reels beat their own normal views.

Pure functions, no I/O. score = views / median(views of the creator's recent reels). A creator needs at least
MIN_SAMPLE scored reels, or there is no honest "normal" to compare against.
"""
from __future__ import annotations

import statistics
from dataclasses import asdict, dataclass, field

from .profile import NormalizedMedia, parse_profile_input

MIN_SAMPLE = 5
DEFAULT_MIN_SCORE = 3.0
VIDEO_TYPES = ("reel", "video")
HOOK_MAX_CHARS = 200


class HandleError(ValueError):
    """The text is not an Instagram profile handle or profile URL."""


def normalize_handle(raw: str) -> str:
    """'@Some.Creator' or 'https://instagram.com/some.creator/reels/' -> 'some.creator'."""
    ok, value = parse_profile_input(raw)
    if not ok:
        raise HandleError(f"{(raw or '').strip()[:80]!r} is not an Instagram handle or profile link ({value})")
    return value


def hook_of(caption: str | None) -> str:
    """The first non-empty caption line, trimmed."""
    for line in (caption or "").splitlines():
        if line.strip():
            return line.strip()[:HOOK_MAX_CHARS]
    return ""


def engagement_rate(likes: int | None, comments: int | None, views: int | None) -> float | None:
    """(likes + comments) / views, or None when views is missing or zero."""
    if not views or (likes is None and comments is None):
        return None
    return round(((likes or 0) + (comments or 0)) / views, 4)


@dataclass
class ScoredReel:
    shortcode: str
    url: str
    caption: str
    hook: str
    views: int
    likes: int | None
    comments: int | None
    posted_at: str | None
    duration: float | None
    thumbnail_url: str | None
    score: float
    engagement: float | None
    outlier: bool


@dataclass
class CreatorScores:
    sample: int
    median_views: float | None
    note: str = ""
    reels: list[ScoredReel] = field(default_factory=list)

    @property
    def outliers(self) -> list[ScoredReel]:
        return [r for r in self.reels if r.outlier]

    def as_dict(self) -> dict:
        return {**asdict(self), "outliers": len(self.outliers)}


def _scoreable(media: list[NormalizedMedia]) -> list[NormalizedMedia]:
    """Reels/videos with a known view count, one per shortcode."""
    seen: dict[str, NormalizedMedia] = {}
    for m in media:
        if m.media_type in VIDEO_TYPES and m.views is not None:
            seen.setdefault(m.shortcode, m)
    return list(seen.values())


def _scored(m: NormalizedMedia, median: float, min_score: float) -> ScoredReel:
    views = m.views or 0
    score = round(views / median, 2)
    return ScoredReel(
        shortcode=m.shortcode, url=f"https://www.instagram.com/reel/{m.shortcode}/",  # the idea flow takes /reel/ links
        caption=m.caption or "", hook=hook_of(m.caption), views=views,
        likes=m.likes, comments=m.comments, posted_at=m.posted_at, duration=m.video_duration_seconds,
        thumbnail_url=m.thumbnail_url, score=score, engagement=engagement_rate(m.likes, m.comments, m.views),
        outlier=score >= min_score)


def score_creator(media: list[NormalizedMedia], min_score: float = DEFAULT_MIN_SCORE) -> CreatorScores:
    """Rank a creator's reels by views / median views (highest first)."""
    videos = _scoreable(media)
    if len(videos) < MIN_SAMPLE:
        return CreatorScores(len(videos), None, f"Too few reels to judge: found {len(videos)} with view counts, "
                                                f"need at least {MIN_SAMPLE}.")
    median = float(statistics.median(m.views or 0 for m in videos))
    if median <= 0:
        return CreatorScores(len(videos), median, "Typical views is zero, so there is nothing to compare against.")
    reels = sorted((_scored(m, median, min_score) for m in videos), key=lambda r: (r.score, r.views), reverse=True)
    return CreatorScores(len(videos), median, "", reels)
