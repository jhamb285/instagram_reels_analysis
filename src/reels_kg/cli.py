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
    from .api_client import GoogleAIClient
    from .pipeline import ingest_screenshot, stage_analyze, stage_extract, stage_bridge

    db = ReelsDB()
    db.migrate()

    console.rule("[bold]Ingest Screenshot[/]")
    reel_id = ingest_screenshot(db, str(path))
    if not reel_id:
        db.close()
        return

    client = GoogleAIClient()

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
    from .api_client import GoogleAIClient
    from .pipeline import stage_analyze
    db = ReelsDB()
    db.migrate()
    client = GoogleAIClient()
    n = stage_analyze(db, client)
    console.print(f"\nAnalyzed {n} reels")
    db.close()


@app.command()
def extract() -> None:
    """Extract knowledge graph entities from analyzed reels."""
    from .api_client import GoogleAIClient
    from .pipeline import stage_extract
    db = ReelsDB()
    db.migrate()
    client = GoogleAIClient()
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
