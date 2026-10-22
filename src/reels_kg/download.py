from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path

import httpx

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

    try:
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
    except subprocess.CalledProcessError:
        if not is_instagram_url(url):
            raise
    # Instagram often refuses anonymous yt-dlp downloads ("empty media response"): use Apify instead
    if not output_path.exists() and is_instagram_url(url):
        post = apify_fetch_post(url)
        if not post.get("videoUrl"):
            raise FileNotFoundError(f"Apify found no video for {url} (type {post.get('type') or 'unknown'})")
        _stream_to_file(post["videoUrl"], output_path)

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
    if not images and config.APIFY_TOKEN:
        images = _apify_download_images(url, slide_dir, shortcode)

    if not images:
        raise FileNotFoundError(
            f"Carousel download failed — no images in {slide_dir}. "
            f"Install instaloader (`pip install instaloader`). "
            f"For private posts, run `instaloader --login YOUR_USERNAME` first."
        )

    # two passes through temp names so a rename never lands on a slide not yet moved
    staged = [img.rename(img.with_name(f".slide_{i}{img.suffix.lower()}")) for i, img in enumerate(images, 1)]
    renamed = [tmp.rename(slide_dir / f"{shortcode}_{i}{tmp.suffix}") for i, tmp in enumerate(staged, 1)]

    combined_hash = _hash_files(renamed)
    return [str(p) for p in renamed], combined_hash


def is_instagram_url(url: str) -> bool:
    return "instagram.com/" in url.lower()


def apify_fetch_post(url: str, client: httpx.Client | None = None) -> dict:
    """One public Instagram post via Apify's instagram-scraper (no login). Returns the dataset item."""
    if not config.APIFY_TOKEN:
        raise RuntimeError(f"Instagram refused the anonymous download of {url}; set APIFY_TOKEN for the Apify fallback")
    http = client or httpx.Client(timeout=config.APIFY_TIMEOUT_SECONDS + 30)
    res = http.post(
        f"{config.APIFY_BASE_URL}/acts/{config.APIFY_SCRAPER_ACTOR}/run-sync-get-dataset-items",
        headers={"Authorization": f"Bearer {config.APIFY_TOKEN}"},  # header, never the query string
        params={"timeout": config.APIFY_TIMEOUT_SECONDS},
        json={"directUrls": [url], "resultsType": "posts", "resultsLimit": 1},
    )
    if res.status_code >= 400:
        raise RuntimeError(f"Apify fallback failed for {url}: HTTP {res.status_code}")
    items = res.json()
    item = items[0] if isinstance(items, list) and items else None
    if not isinstance(item, dict) or item.get("error"):
        reason = (item or {}).get("errorDescription") or (item or {}).get("error") or "no result"
        raise FileNotFoundError(f"Apify could not fetch {url}: {reason}")
    return item


def _stream_to_file(media_url: str, path: Path, client: httpx.Client | None = None) -> None:
    http = client or httpx.Client(timeout=120.0, follow_redirects=True)
    tmp = path.with_suffix(path.suffix + ".part")
    with http.stream("GET", media_url) as res:
        res.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in res.iter_bytes():
                f.write(chunk)
    tmp.rename(path)


def _apify_download_images(url: str, slide_dir: Path, shortcode: str) -> list[Path]:
    post = apify_fetch_post(url)
    image_urls = post.get("images") or [c.get("displayUrl") for c in post.get("childPosts") or []]
    image_urls = [u for u in image_urls if u] or ([post["displayUrl"]] if post.get("displayUrl") else [])
    for i, image_url in enumerate(image_urls, 1):
        _stream_to_file(image_url, slide_dir / f"{shortcode}_{i}.jpg")
    return _find_images(slide_dir)


def _find_images(directory: Path) -> list[Path]:
    """Images in slide order: by the trailing number (_2 before _10), then by name."""
    def order(p: Path) -> tuple[int, str]:
        tail = p.stem.rsplit("_", 1)[-1]
        return (int(tail) if tail.isdigit() else 10**9, p.name)

    return sorted(
        [p for p in directory.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")],
        key=order,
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
