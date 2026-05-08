from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from . import config, prompts
from .api_client import GoogleAIClient
from .models import AnalysisResult, AnalysisSection, Categorization
from .trim import get_duration, trim_if_needed


def _parse_json(text: str) -> dict | None:
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group())
    except json.JSONDecodeError:
        return None


def analyze_video(
    client: GoogleAIClient,
    video_path: str,
    work_dir: str = "/tmp",
) -> AnalysisResult:
    src = str(video_path)
    assert Path(src).exists(), f"Video not found: {src}"

    duration = get_duration(src)
    work = Path(work_dir)
    name = Path(src).stem

    trimmed = trim_if_needed(src, config.MAX_VIDEO_SECONDS, str(work / f"_{name}_trimmed.mp4"))

    video_file = client.upload_video(trimmed)

    sections: dict[str, AnalysisSection] = {}

    try:
        text = client.analyze_with_video(video_file, prompts.CATEGORIZE, max_tokens=512)
        sections["categorize"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_video(video_file, prompts.CONTENT_DNA, max_tokens=4096)
        sections["content_dna"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_video(video_file, prompts.TEMPORAL, max_tokens=1024)
        sections["temporal"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_video(video_file, prompts.QUALITY, max_tokens=1024)
        sections["quality"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_video(
            video_file, prompts.AUDIT, system=prompts.STRATEGIST_SYSTEM, max_tokens=1536
        )
        sections["audit"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_video(video_file, prompts.TRANSCRIPT, max_tokens=4096)
        sections["transcript"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_video(video_file, prompts.AUDIO_DESCRIBE, max_tokens=768)
        sections["audio_describe"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_video(video_file, prompts.AUDIO_STRATEGY, max_tokens=768)
        sections["audio_strategy"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_video(video_file, prompts.DISPLAY_NAME, max_tokens=32)
        display_name = text.strip().strip("\"'").split("\n")[0].strip()
        sections["display_name_gen"] = AnalysisSection(text=display_name)

    finally:
        client.delete_file(video_file)

    cat_data = _parse_json(sections["categorize"].text) or {}
    categorization = Categorization(**{
        k: v for k, v in cat_data.items() if k in Categorization.model_fields
    })

    hook_text = ""
    dna_data = _parse_json(sections.get("content_dna", AnalysisSection(text="")).text) or {}
    if isinstance(dna_data.get("hook"), dict):
        hook_text = dna_data["hook"].get("text", "")

    return AnalysisResult(
        video_name=name,
        display_name=display_name,
        video_path=src,
        post_type="reel",
        duration_seconds=duration,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
        categorization=categorization,
        sections=sections,
        hook_text=hook_text,
    )


def analyze_tweet(
    client: GoogleAIClient,
    tweet_data: dict,
) -> AnalysisResult:
    tweet_text = tweet_data.get("text", "")
    author = tweet_data.get("author", "unknown")
    shortcode = tweet_data.get("shortcode", "unknown")
    has_media = bool(tweet_data.get("video_path") or tweet_data.get("image_paths"))

    sections: dict[str, AnalysisSection] = {}

    if tweet_data.get("video_path") and Path(tweet_data["video_path"]).exists():
        video_path = tweet_data["video_path"]
        duration = get_duration(video_path)
        trimmed = trim_if_needed(video_path, config.MAX_VIDEO_SECONDS, f"/tmp/_{shortcode}_trimmed.mp4")
        video_file = client.upload_video(trimmed)
        try:
            cat_prompt = prompts.TWEET_CATEGORIZE.format(
                tweet_text=tweet_text, author=author, has_media="true",
            )
            text = client.analyze_with_video(video_file, cat_prompt, max_tokens=512)
            sections["categorize"] = AnalysisSection(text=text)
            client.wait_between_calls()

            dna_prompt = prompts.TWEET_CONTENT_DNA.format(tweet_text=tweet_text, author=author)
            text = client.analyze_with_video(video_file, dna_prompt, max_tokens=4096)
            sections["content_dna"] = AnalysisSection(text=text)
            client.wait_between_calls()

            name_prompt = prompts.TWEET_DISPLAY_NAME.format(tweet_text=tweet_text, author=author)
            text = client.analyze_with_video(video_file, name_prompt, max_tokens=32)
            display_name = text.strip().strip("\"'").split("\n")[0].strip()
            sections["display_name_gen"] = AnalysisSection(text=display_name)
        finally:
            client.delete_file(video_file)

    elif tweet_data.get("image_paths"):
        image_files = client.upload_images(tweet_data["image_paths"])
        duration = 0.0
        try:
            cat_prompt = prompts.TWEET_CATEGORIZE.format(
                tweet_text=tweet_text, author=author, has_media="true",
            )
            text = client.analyze_with_images(image_files, cat_prompt, max_tokens=512)
            sections["categorize"] = AnalysisSection(text=text)
            client.wait_between_calls()

            dna_prompt = prompts.TWEET_CONTENT_DNA.format(tweet_text=tweet_text, author=author)
            text = client.analyze_with_images(image_files, dna_prompt, max_tokens=4096)
            sections["content_dna"] = AnalysisSection(text=text)
            client.wait_between_calls()

            name_prompt = prompts.TWEET_DISPLAY_NAME.format(tweet_text=tweet_text, author=author)
            text = client.analyze_with_images(image_files, name_prompt, max_tokens=32)
            display_name = text.strip().strip("\"'").split("\n")[0].strip()
            sections["display_name_gen"] = AnalysisSection(text=display_name)
        finally:
            for f in image_files:
                client.delete_file(f)

    else:
        duration = 0.0
        cat_prompt = prompts.TWEET_CATEGORIZE.format(
            tweet_text=tweet_text, author=author, has_media="false",
        )
        text = client.analyze_text(cat_prompt, max_tokens=512)
        sections["categorize"] = AnalysisSection(text=text)
        client.wait_between_calls()

        dna_prompt = prompts.TWEET_CONTENT_DNA.format(tweet_text=tweet_text, author=author)
        text = client.analyze_text(dna_prompt, max_tokens=4096)
        sections["content_dna"] = AnalysisSection(text=text)
        client.wait_between_calls()

        name_prompt = prompts.TWEET_DISPLAY_NAME.format(tweet_text=tweet_text, author=author)
        text = client.analyze_text(name_prompt, max_tokens=32)
        display_name = text.strip().strip("\"'").split("\n")[0].strip()
        sections["display_name_gen"] = AnalysisSection(text=display_name)

    cat_data = _parse_json(sections["categorize"].text) or {}
    categorization = Categorization(**{
        k: v for k, v in cat_data.items() if k in Categorization.model_fields
    })

    hook_text = ""
    dna_data = _parse_json(sections.get("content_dna", AnalysisSection(text="")).text) or {}
    if isinstance(dna_data.get("hook"), dict):
        hook_text = dna_data["hook"].get("text", "")

    return AnalysisResult(
        video_name=shortcode,
        display_name=display_name,
        video_path=tweet_data.get("video_path") or "",
        post_type="tweet",
        duration_seconds=duration,
        image_count=len(tweet_data.get("image_paths", [])),
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
        categorization=categorization,
        sections=sections,
        hook_text=hook_text,
    )


def analyze_screenshot(
    client: GoogleAIClient,
    image_path: str,
) -> AnalysisResult:
    assert Path(image_path).exists(), f"Screenshot not found: {image_path}"

    name = Path(image_path).stem
    image_files = client.upload_images([image_path])

    sections: dict[str, AnalysisSection] = {}

    try:
        text = client.analyze_with_images(image_files, prompts.SCREENSHOT_CATEGORIZE, max_tokens=512)
        sections["categorize"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_images(image_files, prompts.SCREENSHOT_CONTENT_DNA, max_tokens=4096)
        sections["content_dna"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_images(image_files, prompts.SCREENSHOT_DISPLAY_NAME, max_tokens=32)
        display_name = text.strip().strip("\"'").split("\n")[0].strip()
        sections["display_name_gen"] = AnalysisSection(text=display_name)

    finally:
        for f in image_files:
            client.delete_file(f)

    cat_data = _parse_json(sections["categorize"].text) or {}
    categorization = Categorization(**{
        k: v for k, v in cat_data.items() if k in Categorization.model_fields
    })

    hook_text = ""
    dna_data = _parse_json(sections.get("content_dna", AnalysisSection(text="")).text) or {}
    if isinstance(dna_data.get("hook"), dict):
        hook_text = dna_data["hook"].get("text", "")

    return AnalysisResult(
        video_name=name,
        display_name=display_name,
        video_path=image_path,
        post_type="screenshot",
        duration_seconds=0.0,
        image_count=1,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
        categorization=categorization,
        sections=sections,
        hook_text=hook_text,
    )


def analyze_carousel(
    client: GoogleAIClient,
    image_paths: list[str],
) -> AnalysisResult:
    for p in image_paths:
        assert Path(p).exists(), f"Image not found: {p}"

    name = Path(image_paths[0]).parent.name
    image_files = client.upload_images(image_paths)

    sections: dict[str, AnalysisSection] = {}

    try:
        text = client.analyze_with_images(image_files, prompts.CAROUSEL_CATEGORIZE, max_tokens=512)
        sections["categorize"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_images(image_files, prompts.CAROUSEL_CONTENT_DNA, max_tokens=4096)
        sections["content_dna"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_images(image_files, prompts.CAROUSEL_STRUCTURE, max_tokens=2048)
        sections["carousel_structure"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_images(image_files, prompts.CAROUSEL_VISUAL, max_tokens=1024)
        sections["carousel_visual"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_images(
            image_files, prompts.CAROUSEL_AUDIT, system=prompts.STRATEGIST_SYSTEM, max_tokens=1536
        )
        sections["audit"] = AnalysisSection(text=text)
        client.wait_between_calls()

        text = client.analyze_with_images(image_files, prompts.CAROUSEL_DISPLAY_NAME, max_tokens=32)
        display_name = text.strip().strip("\"'").split("\n")[0].strip()
        sections["display_name_gen"] = AnalysisSection(text=display_name)

    finally:
        for f in image_files:
            client.delete_file(f)

    cat_data = _parse_json(sections["categorize"].text) or {}
    categorization = Categorization(**{
        k: v for k, v in cat_data.items() if k in Categorization.model_fields
    })

    hook_text = ""
    dna_data = _parse_json(sections.get("content_dna", AnalysisSection(text="")).text) or {}
    if isinstance(dna_data.get("hook"), dict):
        hook_text = dna_data["hook"].get("text", "")

    return AnalysisResult(
        video_name=name,
        display_name=display_name,
        video_path=str(Path(image_paths[0]).parent),
        post_type="carousel",
        duration_seconds=0.0,
        image_count=len(image_paths),
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
        categorization=categorization,
        sections=sections,
        hook_text=hook_text,
    )
