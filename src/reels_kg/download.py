from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path

from . import config


def is_tweet_url(url: str) -> bool:
    return bool(re.search(r"(twitter\.com|x\.com)/\w+/status/\d+", url))


def is_tiktok_url(url: str) -> bool:
    return bool(re.search(r"(^|[/.])tiktok\.com/", url))


def extract_tiktok_id(url: str) -> str:
    """`tt_<video id>` for /@user/video/<id> (and /photo/<id>); short vm./vt. links use their code."""
    match = re.search(r"/(?:video|photo)/(\d+)", url)
    if match:
        return f"tt_{match.group(1)}"
    short = re.search(r"(?:vm|vt)\.tiktok\.com/([A-Za-z0-9]+)", url)
    if short:
        return f"tt_{short.group(1)}"
    raise ValueError(f"Cannot extract TikTok video ID from URL: {url}")


def extract_shortcode(url: str) -> str:
    if is_tweet_url(url):
        return extract_tweet_id(url)
    if is_tiktok_url(url):
        return extract_tiktok_id(url)
    match = re.search(r"/(?:reel|p)/([A-Za-z0-9_-]+)", url)
    if not match:
        raise ValueError(f"Cannot extract shortcode from URL: {url}")
    return match.group(1)


def extract_tweet_id(url: str) -> str:
    match = re.search(r"/status/(\d+)", url)
    if not match:
        raise ValueError(f"Cannot extract tweet ID from URL: {url}")
    return f"tw_{match.group(1)}"


def detect_post_type(url: str) -> str:
    if is_tweet_url(url):
        return "tweet"
    if "/reel/" in url:
        return "reel"
    if "/p/" in url:
        return "carousel"
    return "reel"


def normalize_url(url: str) -> str:
    if is_tweet_url(url):
        match = re.search(r"/status/(\d+)", url)
        tid = match.group(1)
        user_match = re.search(r"(?:twitter\.com|x\.com)/(\w+)/status/", url)
        username = user_match.group(1) if user_match else "unknown"
        return f"https://x.com/{username}/status/{tid}"
    if is_tiktok_url(url):
        return url.split("?")[0].rstrip("/")
    shortcode = extract_shortcode(url)
    post_type = detect_post_type(url)
    prefix = "reel" if post_type == "reel" else "p"
    return f"https://www.instagram.com/{prefix}/{shortcode}/"


def download_reel(url: str, output_dir: Path | None = None) -> tuple[str, str]:
    output_dir = output_dir or config.VIDEOS_DIR
    output_dir.mkdir(parents=True, exist_ok=True)

    shortcode = extract_shortcode(url)
    output_path = output_dir / f"{shortcode}.mp4"

    if output_path.exists():
        return str(output_path), file_hash(output_path)

    subprocess.run(
        [
            sys.executable, "-m", "yt_dlp",
            "--format", "best[ext=mp4]/best",
            "--output", str(output_path),
            "--no-playlist",
            "--no-warnings",
            url,
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    if not output_path.exists():
        raise FileNotFoundError(f"Download failed — file not created: {output_path}")

    return str(output_path), file_hash(output_path)


def download_carousel(url: str, output_dir: Path | None = None) -> tuple[list[str], str]:
    output_dir = output_dir or config.VIDEOS_DIR
    output_dir.mkdir(parents=True, exist_ok=True)

    shortcode = extract_shortcode(url)
    slide_dir = output_dir / shortcode
    slide_dir.mkdir(parents=True, exist_ok=True)

    existing = _find_images(slide_dir)
    if existing:
        combined_hash = _hash_files(existing)
        return [str(p) for p in existing], combined_hash

    subprocess.run(
        [
            sys.executable, "-m", "instaloader",
            "--no-videos",
            "--no-metadata-json",
            "--no-captions",
            "--dirname-pattern", str(slide_dir),
            "--filename-pattern", f"{shortcode}_{{shortcode}}",
            "--", f"-{shortcode}",
        ],
        capture_output=True,
        text=True,
        cwd=str(output_dir),
    )

    images = _find_images(slide_dir)

    if not images:
        raise FileNotFoundError(
            f"Carousel download failed — no images in {slide_dir}. "
            f"Install instaloader (`pip install instaloader`). "
            f"For private posts, run `instaloader --login YOUR_USERNAME` first."
        )

    renamed: list[Path] = []
    for i, img in enumerate(images, 1):
        new_name = slide_dir / f"{shortcode}_{i}{img.suffix.lower()}"
        if img != new_name:
            img.rename(new_name)
        renamed.append(new_name)

    combined_hash = _hash_files(renamed)
    return [str(p) for p in renamed], combined_hash


def _find_images(directory: Path) -> list[Path]:
    return sorted(
        [p for p in directory.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")],
        key=lambda p: p.name,
    )


def _hash_files(paths: list[Path]) -> str:
    h = hashlib.md5()
    for p in paths:
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                h.update(chunk)
    return h.hexdigest()


def file_hash(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def download_tweet(url: str, output_dir: Path | None = None) -> dict:
    import json as _json
    import urllib.request

    output_dir = output_dir or config.VIDEOS_DIR
    output_dir.mkdir(parents=True, exist_ok=True)
    shortcode = extract_tweet_id(url)
    result: dict = {"shortcode": shortcode, "url": url, "text": "", "video_path": None, "image_paths": []}

    import ssl
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    oembed_url = f"https://publish.twitter.com/oembed?url={url}&omit_script=true"
    try:
        with urllib.request.urlopen(oembed_url, timeout=15, context=ctx) as resp:
            data = _json.loads(resp.read().decode())
        html = data.get("html", "")
        result["author"] = data.get("author_name", "")
        result["text"] = re.sub(r"<[^>]+>", " ", html).strip()
        result["text"] = re.sub(r"\s+", " ", result["text"]).strip()
    except Exception:
        pass

    if not result["text"] or len(result["text"]) < 20:
        try:
            user_match = re.search(r"(?:twitter\.com|x\.com)/([^/]+)", url)
            tid_match = re.search(r"/status/(\d+)", url)
            nitter_user = user_match.group(1) if user_match else "unknown"
            nitter_tid = tid_match.group(1) if tid_match else "0"
            nitter_url = f"https://nitter.net/{nitter_user}/status/{nitter_tid}"
            req = urllib.request.Request(nitter_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
                page = resp.read().decode("utf-8", errors="replace")
            text_match = re.search(r'class="tweet-content[^"]*"[^>]*>(.*?)</div>', page, re.DOTALL)
            if text_match:
                tweet_html = text_match.group(1)
                result["text"] = re.sub(r"<[^>]+>", " ", tweet_html).strip()
                result["text"] = re.sub(r"\s+", " ", result["text"]).strip()
        except Exception:
            pass

    if not result["text"] or len(result["text"]) < 20:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "yt_dlp", "--dump-json", "--no-download", url],
                capture_output=True, text=True, timeout=30,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                meta = _json.loads(proc.stdout)
                desc = meta.get("description", "") or meta.get("title", "")
                if desc and len(desc) > len(result.get("text", "")):
                    result["text"] = desc
                if not result["author"]:
                    result["author"] = meta.get("uploader", "") or meta.get("channel", "")
        except Exception:
            pass

    video_path = output_dir / f"{shortcode}.mp4"
    if video_path.exists():
        result["video_path"] = str(video_path)
    else:
        try:
            proc = subprocess.run(
                [
                    sys.executable, "-m", "yt_dlp",
                    "--format", "best[ext=mp4]/best",
                    "--output", str(video_path),
                    "--no-playlist",
                    "--no-warnings",
                    url,
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if video_path.exists():
                result["video_path"] = str(video_path)
        except Exception:
            pass

    if not result["video_path"]:
        tweet_dir = output_dir / shortcode
        tweet_dir.mkdir(parents=True, exist_ok=True)
        existing_images = _find_images(tweet_dir)
        if not existing_images:
            try:
                subprocess.run(
                    [
                        sys.executable, "-m", "yt_dlp",
                        "--write-thumbnail",
                        "--skip-download",
                        "--output", str(tweet_dir / f"{shortcode}_%(autonumber)s.%(ext)s"),
                        "--no-warnings",
                        url,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            except Exception:
                pass
            existing_images = _find_images(tweet_dir)

        if existing_images:
            result["image_paths"] = [str(p) for p in existing_images]

    if not result["video_path"] and not result["image_paths"] and not result["text"]:
        result["text"] = f"Tweet by {result.get('author', 'unknown')} at {url} (content could not be fetched — may be an X article or restricted tweet)"

    meta_path = output_dir / f"{shortcode}.json"
    meta_path.write_text(_json.dumps(result, indent=2))

    return result
