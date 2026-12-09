"""Catch-up intake: every reel link Arpit sends to any Kronus Telegram group ends up analysed in the WMV mind map.

Sources of links:
- the Kronus daemon log (every message forwarded to any group's session),
- the WMV Reels page's pending list (links added on the web).

A link is done when ~/.kronus/brain.sqlite has its shortcode with status 'extracted'. Anything else runs through
`reels-kg run` in one batch, then a consistent copy of brain.sqlite and the thumbnails go to the server, whose
worker imports them into the mind map within about a minute. A link that fails MAX_TRIES times is left alone
(its reasons are in the state file); re-sending it on Telegram still works.

Run by launchd (com.wmv.reel-intake) every 30 minutes and at login. `--dry-run` only lists what it would do.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HOME = Path.home()
DAEMON_LOG = HOME / ".claude/channels/telegram/logs/daemon.log"
BRAIN = HOME / ".kronus/brain.sqlite"
WMV_ENV = HOME / ".kronus/wmv-content.env"
STATE = HOME / ".kronus/reel-intake-state.json"
LOCK = HOME / ".kronus/reel-intake.lock"
SERVER = "root@91.99.102.124"
SERVER_DIR = "/opt/reels-kg"
MAX_TRIES = 3
BATCH = 10  # links per run, so one slow run can't hold the lock for hours

# A forwarded message: "[ts] [DEBUG] Sent message to <kind> session for <chat>: <text>"
_MESSAGE = re.compile(r"Sent message to \w+ session for (-?\d+): (.*)")
_IG = re.compile(r"https?://(?:www\.)?instagram\.com/(?:[\w.]+/)?(reel|reels|p|tv)/([A-Za-z0-9_-]{10,})")
_TIKTOK = re.compile(r"https?://(?:www\.|vm\.|vt\.)?tiktok\.com/[^\s\"'<>)]+")


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}] {msg}", flush=True)


def telegram_links(path: Path = DAEMON_LOG) -> dict[str, str]:
    """shortcode-or-url → canonical URL for every reel/post link in messages sent to any group."""
    links: dict[str, str] = {}
    if not path.exists():
        return links
    for line in path.read_text(errors="ignore").splitlines():
        msg = _MESSAGE.search(line)
        if not msg:
            continue
        text = msg.group(2)
        for kind, code in _IG.findall(text):
            links.setdefault(code, f"https://www.instagram.com/{'p' if kind == 'p' else 'reel'}/{code}/")
        for url in _TIKTOK.findall(text):
            links.setdefault(url, url)
    return links


def server_pending() -> dict[str, str]:
    """Links waiting on the WMV Reels page (best effort: an unreachable server just means none)."""
    env = dict(line.split("=", 1) for line in WMV_ENV.read_text().splitlines() if "=" in line and not line.startswith("#")) \
        if WMV_ENV.exists() else {}
    base, token = env.get("WMV_CONTENT_URL", "").strip('"'), env.get("WMV_API_TOKEN", "").strip('"')
    if not base:
        return {}
    req = urllib.request.Request(f"{base}api/reels", headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            pending = json.load(resp).get("pending", [])
    except Exception as e:  # noqa: BLE001 — the Telegram log is still processed
        log(f"server pending list unavailable: {e}")
        return {}
    out = {}
    for p in pending:
        url = p["url"]
        if "instagram.com" in url or "tiktok.com" in url:
            out[p.get("shortcode") or url] = url
    return out


def analysed(brain: Path = BRAIN) -> set[str]:
    """Shortcodes and URLs of reels already extracted locally."""
    if not brain.exists():
        return set()
    conn = sqlite3.connect(f"file:{brain}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT shortcode, url FROM reels WHERE status='extracted'").fetchall()
    finally:
        conn.close()
    return {v for row in rows for v in row if v}


def todo(links: dict[str, str], done: set[str], state: dict) -> dict[str, str]:
    return {key: url for key, url in links.items()
            if key not in done and url not in done and state.get(key, {}).get("tries", 0) < MAX_TRIES}


def run_pipeline(urls: list[str]) -> str:
    reels_kg = REPO / ".venv/bin/reels-kg"
    proc = subprocess.run([str(reels_kg), "run", *urls], cwd=REPO, capture_output=True, text=True, timeout=60 * 60)
    out = (proc.stdout + proc.stderr)[-4000:]
    log(f"reels-kg run exit {proc.returncode}\n{out}")
    return out


def push_to_server() -> None:
    """Copy a consistent snapshot of brain.sqlite (another run may be writing) and the thumbnails."""
    with tempfile.TemporaryDirectory() as tmp:
        snap = Path(tmp) / "brain.sqlite"
        src, dst = sqlite3.connect(f"file:{BRAIN}?mode=ro", uri=True), sqlite3.connect(snap)
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
        subprocess.run(["scp", "-q", "-o", "BatchMode=yes", str(snap), f"{SERVER}:{SERVER_DIR}/brain.sqlite.new"],
                       check=True, timeout=300)
        subprocess.run(["ssh", "-o", "BatchMode=yes", SERVER,
                        f"mv {SERVER_DIR}/brain.sqlite.new {SERVER_DIR}/brain.sqlite"], check=True, timeout=60)
    for name in ("reel-thumbs", "reel-refs"):  # reel-refs: every slide or frame, for content made from a reference
        folder = REPO / name
        if folder.is_dir():
            subprocess.run(["rsync", "-a", "-e", "ssh -o BatchMode=yes", f"{folder}/", f"{SERVER}:{SERVER_DIR}/{name}/"],
                           check=True, timeout=600)
    log("pushed brain.sqlite, reel-thumbs and reel-refs to the server")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="list the links that would be analysed, change nothing")
    args = parser.parse_args()

    lock = LOCK.open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another intake run is active; skipping")
        return 0

    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    links = {**telegram_links(), **server_pending()}
    wanted = todo(links, analysed(), state)
    log(f"{len(links)} links sent, {len(wanted)} not analysed yet")
    if args.dry_run or not wanted:
        for key, url in wanted.items():
            print(f"  {key}  {url}")
        return 0

    batch = dict(list(wanted.items())[:BATCH])
    output = run_pipeline(list(batch.values()))
    done = analysed()
    for key, url in batch.items():
        if key in done or url in done:
            state.pop(key, None)
            continue
        entry = state.setdefault(key, {"url": url, "tries": 0})
        entry["tries"] += 1
        entry["last_try"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        entry["last_output"] = output[-500:]
    STATE.write_text(json.dumps(state, indent=2))
    if any(key in done or url in done for key, url in batch.items()):
        push_to_server()
    return 0


if __name__ == "__main__":
    sys.exit(main())
