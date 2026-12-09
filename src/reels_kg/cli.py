from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from .db import ReelsDB
from .models import ReelStatus

app = typer.Typer(name="reels-kg", help="Instagram Reels knowledge graph pipeline")
console = Console()


@app.command()
def run(
    urls: list[str] = typer.Argument(..., help="Instagram reel or carousel URLs to process"),
) -> None:
    """Run the full pipeline: ingest -> download -> analyze -> extract -> bridge. Supports both reels (/reel/) and carousels (/p/)."""
    from .pipeline import run_pipeline
    run_pipeline(urls)


@app.command()
def ingest(
    urls: list[str] = typer.Argument(..., help="Instagram reel or carousel URLs to add"),
) -> None:
    """Add reel or carousel URLs to the database without processing."""
    from .pipeline import ingest_urls
    db = ReelsDB()
    db.migrate()
    added = ingest_urls(db, urls)
    console.print(f"\nAdded {added} reels")
    db.close()


@app.command()
def ingest_file(
    path: Path = typer.Argument(..., help="File with one URL per line"),
) -> None:
    """Add reel URLs from a file."""
    from .pipeline import ingest_urls
    urls = [line.strip() for line in path.read_text().splitlines() if line.strip() and not line.startswith("#")]
    db = ReelsDB()
    db.migrate()
    added = ingest_urls(db, urls)
    console.print(f"\nAdded {added} reels from {path}")
    db.close()


@app.command()
def ingest_instagram_export(
    path: Path = typer.Argument(..., help="Path to Instagram data export JSON (saved_posts.json or saved_saved_collections.json)"),
) -> None:
    """Import saved reels from Instagram data export JSON."""
    from .pipeline import ingest_urls
    import json as _json

    data = _json.loads(path.read_text())

    urls: list[str] = []
    items = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for key in ("saved_saved_media", "saved_saved_collections", "saved_media", "saved_posts"):
            if key in data:
                items = data[key] if isinstance(data[key], list) else []
                break
        if not items:
            for val in data.values():
                if isinstance(val, list):
                    items = val
                    break

    for item in items:
        href = ""
        if isinstance(item, dict):
            href = item.get("string_map_data", {}).get("Saved on", {}).get("href", "")
            if not href:
                for val in item.get("string_map_data", {}).values():
                    if isinstance(val, dict) and "href" in val:
                        href = val["href"]
                        break
            if not href:
                href = item.get("href", "") or item.get("url", "") or item.get("link", "")
        elif isinstance(item, str):
            href = item

        if href and ("/reel/" in href or "/p/" in href):
            urls.append(href)

    console.print(f"Found {len(urls)} reel URLs in export")
    db = ReelsDB()
    db.migrate()
    added = ingest_urls(db, urls)
    console.print(f"\nAdded {added} reels from Instagram export")
    db.close()


@app.command()
def screenshot(
    path: Path = typer.Argument(..., help="Path to a screenshot image file"),
) -> None:
    """Ingest a screenshot image and run it through analyze -> extract -> bridge."""
    from .pipeline import ingest_screenshot, make_client, stage_analyze, stage_extract, stage_bridge

    db = ReelsDB()
    db.migrate()

    console.rule("[bold]Ingest Screenshot[/]")
    reel_id = ingest_screenshot(db, str(path))
    if not reel_id:
        db.close()
        return

    client = make_client()

    console.rule("[bold]Analyze[/]")
    analyzed = stage_analyze(db, client)
    console.print(f"  Analyzed {analyzed}\n")

    console.rule("[bold]Extract[/]")
    extracted = stage_extract(db, client)
    console.print(f"  Extracted {extracted}\n")

    console.rule("[bold]Bridge[/]")
    bridged = stage_bridge(db)
    console.print()

    stats = db.stats()
    console.rule("[bold]Summary[/]")
    console.print(f"  Reels: {stats['reels']} | Entities: {stats['entities']} | Edges: {stats['edges']}")
    db.close()


@app.command()
def download() -> None:
    """Download all pending reels."""
    from .pipeline import stage_download
    db = ReelsDB()
    db.migrate()
    n = stage_download(db)
    console.print(f"\nDownloaded {n} reels")
    db.close()


@app.command()
def analyze() -> None:
    """Analyze all downloaded reels."""
    from .pipeline import make_client, stage_analyze
    db = ReelsDB()
    db.migrate()
    client = make_client()
    n = stage_analyze(db, client)
    console.print(f"\nAnalyzed {n} reels")
    db.close()


@app.command()
def extract() -> None:
    """Extract knowledge graph entities from analyzed reels."""
    from .pipeline import make_client, stage_extract
    db = ReelsDB()
    db.migrate()
    client = make_client()
    n = stage_extract(db, client)
    console.print(f"\nExtracted entities from {n} reels")
    db.close()


@app.command()
def bridge() -> None:
    """Bridge reel entities to existing brain nodes."""
    from .pipeline import stage_bridge
    db = ReelsDB()
    db.migrate()
    n = stage_bridge(db)
    console.print(f"\nBridged {n} edges")
    db.close()


@app.command()
def status() -> None:
    """Show pipeline status and statistics."""
    db = ReelsDB()
    db.migrate()

    table = Table(title="Pipeline Status")
    table.add_column("Status", style="bold")
    table.add_column("Count", justify="right")

    for s in ReelStatus:
        count = len(db.get_reels_by_status(s))
        color = {"pending": "yellow", "downloaded": "blue", "analyzed": "cyan",
                 "extracted": "green", "failed": "red"}.get(s.value, "white")
        table.add_row(f"[{color}]{s.value}[/]", str(count))

    console.print(table)
    console.print()

    stats = db.stats()
    console.print(f"Total entities: [bold]{stats['entities']}[/]")
    console.print(f"Total edges: [bold]{stats['edges']}[/]")
    db.close()


@app.command()
def entities(
    entity_type: Optional[str] = typer.Option(None, "--type", "-t", help="Filter by entity type"),
    limit: int = typer.Option(30, "--limit", "-n"),
) -> None:
    """List extracted entities."""
    db = ReelsDB()
    db.migrate()

    query = "SELECT * FROM reel_entities"
    params: list = []
    if entity_type:
        query += " WHERE entity_type=?"
        params.append(entity_type)
    query += " ORDER BY mention_count DESC LIMIT ?"
    params.append(limit)

    rows = db.conn.execute(query, params).fetchall()

    table = Table(title="Entities")
    table.add_column("ID", justify="right")
    table.add_column("Name")
    table.add_column("Type")
    table.add_column("Mentions", justify="right")

    for row in rows:
        table.add_row(str(row["id"]), row["name"], row["entity_type"], str(row["mention_count"]))

    console.print(table)
    db.close()


@app.command()
def search(
    query: str = typer.Argument(..., help="Search query for entities"),
    limit: int = typer.Option(10, "--limit", "-n"),
) -> None:
    """Search entities by name."""
    db = ReelsDB()
    db.migrate()

    rows = db.search_entities(query, limit)
    table = Table(title=f"Search: {query}")
    table.add_column("ID", justify="right")
    table.add_column("Name")
    table.add_column("Type")
    table.add_column("Mentions", justify="right")

    for row in rows:
        table.add_row(str(row["id"]), row["name"], row["entity_type"], str(row["mention_count"]))

    console.print(table)
    db.close()


@app.command()
def neighbors(
    entity_id: int = typer.Argument(..., help="Entity ID to find neighbors for"),
) -> None:
    """Show all edges connected to an entity."""
    db = ReelsDB()
    db.migrate()

    edges = db.get_entity_edges(entity_id)
    table = Table(title=f"Edges for entity {entity_id}")
    table.add_column("Source Type")
    table.add_column("Source ID", justify="right")
    table.add_column("Edge Type")
    table.add_column("Target Type")
    table.add_column("Target ID", justify="right")
    table.add_column("Context")

    for edge in edges:
        table.add_row(
            edge["source_type"], str(edge["source_id"]),
            edge["edge_type"],
            edge["target_type"], str(edge["target_id"]),
            edge["context"] or "",
        )

    console.print(table)
    db.close()


@app.command()
def brief(
    source: str = typer.Argument(
        "latest",
        help="Reel source: 'latest', numeric id, shortcode, or Instagram URL",
    ),
    out_dir: Optional[Path] = typer.Option(
        None,
        "--out-dir",
        help="Override output directory (default: ~/.kronus/briefs/)",
    ),
    print_path: bool = typer.Option(
        False,
        "--print-path",
        help="Print only the absolute output path (machine-readable, suppresses banner).",
    ),
) -> None:
    """Generate a content brief markdown for a reel — feeds downstream content skills/agents."""
    from .brief import write_brief

    db = ReelsDB()
    db.migrate()
    try:
        path = write_brief(db, source, out_dir=out_dir)
    except ValueError as e:
        console.print(f"[red]error:[/] {e}")
        raise typer.Exit(code=1)
    finally:
        db.close()

    if print_path:
        print(str(path))
    else:
        console.print(f"[green]wrote[/] {path}")


@app.command()
def retry_failed() -> None:
    """Reset failed reels to pending for reprocessing."""
    db = ReelsDB()
    db.migrate()
    failed = db.get_reels_by_status(ReelStatus.FAILED)
    for reel in failed:
        db.update_reel(reel["id"], status=ReelStatus.PENDING.value, error_message=None)
    console.print(f"Reset {len(failed)} failed reels to pending")
    db.close()


if __name__ == "__main__":
    app()


# ── WMV content system ──

wmv_app = typer.Typer(name="wmv", help="WMV content system: mind map ingest and extraction")
app.add_typer(wmv_app, name="wmv")


@wmv_app.command("ingest")
def wmv_ingest(
    db_path: Optional[Path] = typer.Option(None, "--db", help="WMV DB path (default: WMV_DB_PATH)"),
    skip_reels: bool = typer.Option(False, "--skip-reels", help="Don't import reels from the brain DB"),
    show_warnings: bool = typer.Option(False, "--warnings", help="Print every parser warning"),
) -> None:
    """Deterministic ingest of the marketing + video sources (safe to re-run; upserts only)."""
    from .wmv.db import WMVDB
    from .wmv.ingest_md import ingest_all
    from .wmv.ingest_reels import import_reels

    db = WMVDB(db_path)
    report = ingest_all(db)
    reels = {"skipped": "--skip-reels"} if skip_reels else import_reels(db)
    stats = db.stats()
    db.close()

    table = Table(title=f"WMV mind map — {db.db_path}")
    table.add_column("Node type")
    table.add_column("Count", justify="right")
    for node_type, count in stats["nodes_by_type"].items():
        table.add_row(node_type, str(count))
    console.print(table)
    edges = Table(title="Edges")
    edges.add_column("Edge type")
    edges.add_column("Count", justify="right")
    for edge_type, count in stats["edges_by_type"].items():
        edges.add_row(edge_type, str(count))
    console.print(edges)
    console.print(f"Statuses: {stats['nodes_by_status']}")
    console.print(f"Reels import: {reels}")
    console.print(f"Kill-gated hooks: {report['kill_gated_hooks']} · feedback rows: {stats['feedback']}")
    console.print(f"[yellow]{len(report['warnings'])} parser warnings[/yellow]")
    if show_warnings:
        for warning in report["warnings"]:
            console.print(f"  - {warning}")


@wmv_app.command("extract")
def wmv_extract(
    db_path: Optional[Path] = typer.Option(None, "--db", help="WMV DB path (default: WMV_DB_PATH)"),
    paths: Optional[list[Path]] = typer.Argument(None, help="Markdown files (default: founder/research/tone prose)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="List the files and estimated cost; no API calls"),
) -> None:
    """Gemini prose extraction (costs money; respects WMV_DAILY_USD_CAP). Low-confidence edges → review queue."""
    from .wmv import config as wmv_config
    from .wmv.db import WMVDB
    from .wmv.extract import default_prose_sources, estimate_cost_usd, extract_document, make_client

    files = list(paths) if paths else default_prose_sources()
    est = sum(estimate_cost_usd(p.stat().st_size + 4000, 8192 * 4) for p in files)
    console.print(f"{len(files)} files · worst-case estimate ${est:.3f} · cap ${wmv_config.WMV_DAILY_USD_CAP:.2f}")
    if dry_run:
        for p in files:
            console.print(f"  - {p}")
        return
    db = WMVDB(db_path)
    db.migrate()
    client = make_client()
    for p in files:
        stats = extract_document(db, client, p, f"marketing:{p.name}")
        console.print(f"{p.name}: +{stats.nodes_created} nodes, {stats.nodes_merged} merged, "
                      f"+{stats.edges_added} edges, {stats.edges_queued} queued, ${stats.cost_usd:.4f}")
    db.close()


@wmv_app.command("ideas")
def wmv_ideas(
    n: int = typer.Option(10, "--n", min=1, max=10, help="How many ideas (transfer mode always makes 3)"),
    mock: bool = typer.Option(False, "--mock", help="Use the deterministic mock LLM (no API calls, no cost)"),
    db_path: Optional[Path] = typer.Option(None, "--db", help="WMV DB path (default: WMV_DB_PATH)"),
    mode: str = typer.Option("gap", "--mode", help="gap | transfer"),
    angle_id: Optional[int] = typer.Option(None, "--angle-id"),
    persona_id: Optional[int] = typer.Option(None, "--persona-id"),
    emotion: Optional[str] = typer.Option(None, "--emotion", help="Emotion name or node id"),
    structure_id: Optional[int] = typer.Option(None, "--structure-id", help="Required for --mode transfer"),
    seed: Optional[int] = typer.Option(None, "--seed", help="Fix the sampling seed"),
) -> None:
    """Idea discovery: gap search over the mind map, scored and diversified, one LLM call per idea."""
    from .wmv.db import WMVDB
    from .wmv.ideas import DiscoveryError, Filters, discover, make_client, resolve_emotion

    db = WMVDB(db_path)
    db.migrate()
    try:
        filters = Filters(angle_id=angle_id, persona_id=persona_id, emotion_id=resolve_emotion(db, emotion),
                          structure_id=structure_id)
        result = discover(db, n, filters, mode, client=make_client(mock=True if mock else None), seed=seed)
    except DiscoveryError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    finally:
        db.close()
    table = Table(title=f"{len(result['ideas'])} ideas · pool {result['pool']} · seed {result['seed']} · ${result['cost_usd']:.4f}")
    for col in ("id", "score", "angle", "persona", "emotion", "format", "title / hook A"):
        table.add_column(col, overflow="fold")
    for idea in result["ideas"]:
        members = {p["type"]: p["title"] for p in idea["provenance"]}
        table.add_row(str(idea["id"]), f"{idea['score'].get('total', 0):.2f}", members.get("angle", ""),
                      members.get("persona", ""), members.get("emotion", ""), members.get("format", ""),
                      f"{idea['title']}\nA: {idea['hooks'].get('A', '')}")
    console.print(table)
    for error in result["errors"]:
        console.print(f"[yellow]failed: {error}[/yellow]")


@wmv_app.command("import-reels")
def wmv_import_reels(
    source: Path = typer.Option(..., "--source", help="Kronus brain.sqlite with the saved reels (opened read-only)"),
    db_path: Optional[Path] = typer.Option(None, "--db", help="WMV DB path (default: WMV_DB_PATH)"),
) -> None:
    """Import/refresh the saved reels as `reel` nodes (upsert by shortcode/url; safe to re-run)."""
    from .wmv.db import WMVDB
    from .wmv.ingest_reels import import_reels

    db = WMVDB(db_path)
    db.migrate()
    try:
        result = import_reels(db, source)
    finally:
        db.close()
    if result.get("skipped"):
        console.print(f"[red]{result['skipped']}[/red]")
        raise typer.Exit(1)
    console.print(f"Imported {result['reels']} reels · {result['entities']} entities · {result['edges']} edges · "
                  f"{result['pending']} new pending links")


@wmv_app.command("regroup")
def wmv_regroup(db_path: Optional[Path] = typer.Option(None, "--db", help="WMV DB path (default: WMV_DB_PATH)")) -> None:
    """Fold reel-derived structures/formats into the taxonomy groups and hide doc work items (safe to re-run)."""
    from .wmv.db import WMVDB
    from .wmv.regroup import regroup

    db = WMVDB(db_path)
    db.migrate()
    try:
        result = regroup(db)
    finally:
        db.close()
    for node_type in result["before"]:
        console.print(f"{node_type}: {result['before'][node_type]} → {result['after'][node_type]} in the mind map")
    console.print(f"hidden {result.get('hidden', 0)} merged/tagged/dropped · {result.get('edges_copied', 0)} edges "
                  f"copied · {result.get('became_group', 0)} renamed into groups · {result.get('unsorted', 0)} "
                  f"unsorted · {result['work_items_hidden']} work items hidden")


@wmv_app.command("agent")
def wmv_agent(
    once: bool = typer.Option(False, "--once", help="Answer what's queued, then exit (no reel intake)"),
    no_intake: bool = typer.Option(False, "--no-intake", help="Don't run the 30-minute reel intake"),
) -> None:
    """Mac agent: answer the server's copy AI calls with headless Claude, and run reel intake every 30 min."""
    import logging

    from .wmv.mac_agent import serve

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    serve(once=once, intake=not no_intake)


@wmv_app.command("reel-refs")
def wmv_reel_refs(
    videos: list[Path] = typer.Option(..., "--videos", help="Folder of <shortcode>.mp4 / <shortcode>/ images (repeatable)"),
    out: Path = typer.Option(..., "--out", help="Reference pack folder (serve it with WMV_REEL_REFS_DIR)"),
    db_path: Optional[Path] = typer.Option(None, "--db", help="WMV DB path (default: WMV_DB_PATH)"),
) -> None:
    """Every slide of each saved post (eight frames of each reel) as <shortcode>/<NN>.jpg. Existing packs are kept."""
    from .wmv.db import WMVDB
    from .wmv.reels import ensure_schema, make_ref_packs

    db = WMVDB(db_path)
    ensure_schema(db)
    try:
        result = make_ref_packs(db, list(videos), out)
    finally:
        db.close()
    if result.get("error"):
        console.print(f"[red]{result['error']}[/red]")
        raise typer.Exit(1)
    console.print(f"{result['made']} made · {result['skipped']} already there · {len(result['missing'])} without "
                  f"local media → {result['out']}")


@wmv_app.command("reel-thumbs")
def wmv_reel_thumbs(
    videos: list[Path] = typer.Option(..., "--videos", help="Folder of <shortcode>.mp4 / <shortcode>/ images (repeatable)"),
    out: Path = typer.Option(..., "--out", help="Thumbnail folder (serve it with WMV_REEL_THUMBS_DIR)"),
    db_path: Optional[Path] = typer.Option(None, "--db", help="WMV DB path (default: WMV_DB_PATH)"),
) -> None:
    """One 360px JPG per imported reel at ~1 s (first image for carousels). Existing thumbs are kept."""
    from .wmv.db import WMVDB
    from .wmv.reels import ensure_schema, make_thumbs

    db = WMVDB(db_path)
    ensure_schema(db)
    try:
        result = make_thumbs(db, list(videos), out)
    finally:
        db.close()
    if result.get("error"):
        console.print(f"[red]{result['error']}[/red]")
        raise typer.Exit(1)
    console.print(f"{result['made']} made · {result['skipped']} already there · {len(result['missing'])} without "
                  f"local media · {len(result['failed'])} failed → {result['out']}")
    if result["missing"]:
        console.print(f"[yellow]no media: {', '.join(result['missing'])}[/yellow]")
    if result["failed"]:
        console.print(f"[yellow]ffmpeg failed: {', '.join(result['failed'])}[/yellow]")
