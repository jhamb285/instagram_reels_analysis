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


def _ask_all(client: GoogleAIClient, media, tasks: dict[str, tuple[str, str | None, int]], ask) -> dict[str, str]:
    """Every analysis prompt for one post: a single batched call when the client supports it
    (ClaudeCodeClient), otherwise one call per prompt with the usual pause in between."""
    if hasattr(client, "ask_all"):
        return client.ask_all(media, {name: (prompt, system) for name, (prompt, system, _) in tasks.items()})
    answers: dict[str, str] = {}
    for i, (name, (prompt, system, max_tokens)) in enumerate(tasks.items()):
        if i:
            client.wait_between_calls()
        answers[name] = ask(media, prompt, system=system, max_tokens=max_tokens)
    return answers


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

    try:
        answers = _ask_all(client, video_file, {
            "categorize": (prompts.CATEGORIZE, None, 512),
            "content_dna": (prompts.CONTENT_DNA, None, 4096),
            "temporal": (prompts.TEMPORAL, None, 1024),
            "quality": (prompts.QUALITY, None, 1024),
            "audit": (prompts.AUDIT, prompts.STRATEGIST_SYSTEM, 1536),
            "transcript": (prompts.TRANSCRIPT, None, 4096),
            "audio_describe": (prompts.AUDIO_DESCRIBE, None, 768),
            "audio_strategy": (prompts.AUDIO_STRATEGY, None, 768),
            "display_name_gen": (prompts.DISPLAY_NAME, None, 32),
        }, client.analyze_with_video)
    finally:
        client.delete_file(video_file)

    display_name = answers.pop("display_name_gen").strip().strip("\"'").split("\n")[0].strip()
    sections = {name: AnalysisSection(text=text) for name, text in answers.items()}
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

    try:
        answers = _ask_all(client, image_files, {
            "categorize": (prompts.CAROUSEL_CATEGORIZE, None, 512),
            "content_dna": (prompts.CAROUSEL_CONTENT_DNA, None, 4096),
            "carousel_structure": (prompts.CAROUSEL_STRUCTURE, None, 2048),
            "carousel_visual": (prompts.CAROUSEL_VISUAL, None, 1024),
            "audit": (prompts.CAROUSEL_AUDIT, prompts.STRATEGIST_SYSTEM, 1536),
            "display_name_gen": (prompts.CAROUSEL_DISPLAY_NAME, None, 32),
        }, client.analyze_with_images)
    finally:
        for f in image_files:
            client.delete_file(f)

    display_name = answers.pop("display_name_gen").strip().strip("\"'").split("\n")[0].strip()
    sections = {name: AnalysisSection(text=text) for name, text in answers.items()}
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
