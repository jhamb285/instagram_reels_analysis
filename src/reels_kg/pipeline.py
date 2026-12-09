from __future__ import annotations

import json
from pathlib import Path

from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn

from . import config
from .analysis import analyze_carousel, analyze_screenshot, analyze_tweet, analyze_video
from .api_client import GoogleAIClient
from .db import ReelsDB
from .download import (
    detect_post_type,
    download_carousel,
    download_reel,
    download_tweet,
    extract_shortcode,
    normalize_url,
)
from .extraction import extract_knowledge_graph
from .graph import bridge_to_brain
from .models import ReelStatus

console = Console()


def ingest_screenshot(db: ReelsDB, image_path: str) -> int | None:
    path = Path(image_path).resolve()
    if not path.exists():
        console.print(f"  [red]![/] File not found: {path}")
        return None

    shortcode = f"ss_{path.stem}"
    dest = config.VIDEOS_DIR / f"{shortcode}{path.suffix}"
    config.VIDEOS_DIR.mkdir(parents=True, exist_ok=True)

    if not dest.exists():
        import shutil
        shutil.copy2(str(path), str(dest))

    try:
        cur = db.conn.execute(
            "INSERT INTO reels(url, shortcode) VALUES(?, ?)",
            (f"screenshot://{path.name}", shortcode),
        )
        db.conn.commit()
        reel_id = cur.lastrowid
    except Exception:
        row = db.get_reel_by_shortcode(shortcode)
        if row and row["status"] == ReelStatus.EXTRACTED.value:
            console.print(f"  [dim]=[/] {shortcode} (already processed)")
            return None
        reel_id = row["id"] if row else None

    if reel_id:
        db.update_reel(
            reel_id,
            post_type="screenshot",
            local_path=str(dest),
            content_hash="",
            image_count=1,
            status=ReelStatus.DOWNLOADED.value,
        )
        console.print(f"  [green]+[/] {shortcode} (screenshot)")

    return reel_id


def ingest_urls(db: ReelsDB, urls: list[str]) -> int:
    added = 0
    for url in urls:
        try:
            shortcode = extract_shortcode(url)
            canonical = normalize_url(url)
            post_type = detect_post_type(url)
            result = db.ingest_url(canonical, shortcode)
            if result:
                db.update_reel(result, post_type=post_type)
                added += 1
                console.print(f"  [green]+[/] {shortcode} ({post_type})")
            elif (row := db.get_reel_by_shortcode(shortcode)) and row["status"] == ReelStatus.FAILED.value:
                # re-sending a failed link retries it from the start
                db.update_reel(row["id"], status=ReelStatus.PENDING.value, error_message=None)
                added += 1
                console.print(f"  [yellow]↻[/] {shortcode} (retrying failed)")
            else:
                console.print(f"  [dim]=[/] {shortcode} (already exists)")
        except ValueError as e:
            console.print(f"  [red]![/] {url}: {e}")
    return added


def stage_download(db: ReelsDB) -> int:
    reels = db.get_reels_by_status(ReelStatus.PENDING)
    if not reels:
        return 0

    downloaded = 0
    with Progress(SpinnerColumn(), TextColumn("{task.description}"), console=console) as progress:
        task = progress.add_task(f"Downloading {len(reels)} reels...", total=len(reels))
        for reel in reels:
            try:
                post_type = reel["post_type"] if "post_type" in reel.keys() else "reel"

                if post_type == "tweet":
                    tweet_data = download_tweet(reel["url"])
                    local_path = tweet_data.get("video_path") or ""
                    if tweet_data.get("image_paths"):
                        local_path = json.dumps(tweet_data["image_paths"])
                    meta_path = str(config.VIDEOS_DIR / f"{reel['shortcode']}.json")
                    db.update_reel(
                        reel["id"],
                        local_path=meta_path,
                        content_hash="",
                        image_count=len(tweet_data.get("image_paths", [])),
                        status=ReelStatus.DOWNLOADED.value,
                    )
                elif post_type == "carousel":
                    image_paths, content_hash = download_carousel(reel["url"])
                    db.update_reel(
                        reel["id"],
                        local_path=json.dumps(image_paths),
                        content_hash=content_hash,
                        image_count=len(image_paths),
                        status=ReelStatus.DOWNLOADED.value,
                    )
                else:
                    local_path, content_hash = download_reel(reel["url"])
                    from .trim import get_duration
                    duration = get_duration(local_path)
                    db.update_reel(
                        reel["id"],
                        local_path=local_path,
                        content_hash=content_hash,
                        duration_seconds=duration,
                        status=ReelStatus.DOWNLOADED.value,
                    )

                downloaded += 1
            except Exception as e:
                db.mark_failed(reel["id"], str(e))
                console.print(f"  [red]Failed[/] {reel['shortcode']}: {e}")
            progress.advance(task)

    return downloaded


def stage_analyze(db: ReelsDB, client: GoogleAIClient) -> int:
    reels = db.get_reels_by_status(ReelStatus.DOWNLOADED)
    if not reels:
        return 0

    analyzed = 0
    with Progress(SpinnerColumn(), TextColumn("{task.description}"), console=console) as progress:
        task = progress.add_task(f"Analyzing {len(reels)} reels...", total=len(reels))
        for reel in reels:
            try:
                post_type = reel["post_type"] if "post_type" in reel.keys() else "reel"

                if post_type == "tweet":
                    tweet_meta = json.loads(Path(reel["local_path"]).read_text())
                    result = analyze_tweet(client, tweet_meta)
                elif post_type == "screenshot":
                    result = analyze_screenshot(client, reel["local_path"])
                elif post_type == "carousel":
                    image_paths = json.loads(reel["local_path"])
                    result = analyze_carousel(client, image_paths)
                else:
                    result = analyze_video(client, reel["local_path"])

                db.update_reel(
                    reel["id"],
                    display_name=result.display_name,
                    hook_text=result.hook_text,
                    categorization=result.categorization.model_dump_json(),
                    analysis_json=result.model_dump_json(),
                    status=ReelStatus.ANALYZED.value,
                    analyzed_at="now",
                )
                analyzed += 1
                console.print(f"  [green]Analyzed[/] {result.display_name}")
            except Exception as e:
                db.mark_failed(reel["id"], str(e))
                console.print(f"  [red]Failed[/] {reel['shortcode']}: {e}")
            progress.advance(task)

    return analyzed


def stage_extract(db: ReelsDB, client: GoogleAIClient) -> int:
    reels = db.get_reels_by_status(ReelStatus.ANALYZED)
    if not reels:
        return 0

    extracted = 0
    with Progress(SpinnerColumn(), TextColumn("{task.description}"), console=console) as progress:
        task = progress.add_task(f"Extracting entities from {len(reels)} reels...", total=len(reels))
        for reel in reels:
            try:
                from .models import AnalysisResult
                analysis = AnalysisResult.model_validate_json(reel["analysis_json"])
                kg = extract_knowledge_graph(client, analysis)
                db.store_graph(reel["id"], kg)
                extracted += 1
                console.print(
                    f"  [green]Extracted[/] {reel['display_name'] or reel['shortcode']}: "
                    f"{len(kg.entities)} entities, {len(kg.relationships)} relationships"
                )
            except Exception as e:
                db.mark_failed(reel["id"], str(e))
                console.print(f"  [red]Failed[/] {reel['shortcode']}: {e}")
            progress.advance(task)

    return extracted


def stage_bridge(db: ReelsDB) -> int:
    bridged = bridge_to_brain(db)
    if bridged:
        console.print(f"  [green]Bridged[/] {bridged} entity-to-brain edges")
    return bridged


def stage_thumbs(db: ReelsDB, out_dir: Path | None = None) -> int:
    """A thumbnail for every analysed reel that lacks one (the WMV Reels page shows them)."""
    from .wmv.reels import THUMB_RE, find_media, make_thumb

    out_dir = out_dir or config.THUMBS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    made = 0
    for row in db.conn.execute("SELECT shortcode, local_path FROM reels WHERE status=?", (ReelStatus.EXTRACTED.value,)):
        out = out_dir / f"{row['shortcode']}.jpg"
        if not THUMB_RE.match(out.name) or out.is_file():
            continue
        media = find_media(row["shortcode"], row["local_path"], [config.VIDEOS_DIR])
        if media and make_thumb(media, out):
            made += 1
    return made


def stage_refs(db: ReelsDB, out_dir: Path | None = None) -> int:
    """A reference pack (every slide of a post, eight frames of a reel) for every analysed reel that lacks one.
    WMV content made from a reference is written and built while looking at these."""
    from .wmv.reels import make_ref_pack

    out_dir = out_dir or config.REFS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    made = 0
    for row in db.conn.execute("SELECT shortcode, local_path FROM reels WHERE status=?", (ReelStatus.EXTRACTED.value,)):
        if make_ref_pack(row["shortcode"] or "", row["local_path"], [config.VIDEOS_DIR], out_dir):
            made += 1
    return made


def make_client() -> GoogleAIClient:
    """REELS_LLM=claude → headless Claude Code (subscription, no API key); default Gemini."""
    if config.REELS_LLM == "claude":
        from .claude_client import ClaudeCodeClient

        return ClaudeCodeClient()  # type: ignore[return-value]  # same duck-typed interface
    return GoogleAIClient()


def run_pipeline(urls: list[str]) -> dict[str, int]:
    db = ReelsDB()
    db.migrate()

    console.rule("[bold]Stage 1: Ingest[/]")
    ingested = ingest_urls(db, urls)
    console.print(f"  Added {ingested} new reels\n")

    console.rule("[bold]Stage 2: Download[/]")
    downloaded = stage_download(db)
    console.print(f"  Downloaded {downloaded} reels\n")

    client = make_client()

    console.rule("[bold]Stage 3: Analyze[/]")
    analyzed = stage_analyze(db, client)
    console.print(f"  Analyzed {analyzed} reels\n")

    console.rule("[bold]Stage 4: Extract[/]")
    extracted = stage_extract(db, client)
    console.print(f"  Extracted {extracted} reels\n")

    console.rule("[bold]Stage 5: Bridge[/]")
    bridged = stage_bridge(db)
    thumbs = stage_thumbs(db)
    refs = stage_refs(db)
    console.print(f"  Thumbnails made: {thumbs} → {config.THUMBS_DIR}")
    console.print(f"  Reference packs made: {refs} → {config.REFS_DIR}\n")

    stats = db.stats()
    console.rule("[bold]Summary[/]")
    console.print(f"  Reels: {stats['reels']} | Entities: {stats['entities']} | Edges: {stats['edges']}")

    db.close()
    return {
        "ingested": ingested,
        "downloaded": downloaded,
        "analyzed": analyzed,
        "extracted": extracted,
        "bridged": bridged,
    }
