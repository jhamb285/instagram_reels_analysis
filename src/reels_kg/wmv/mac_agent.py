"""The Mac agent (`reels-kg wmv agent`): answers the server's AI calls with headless Claude and runs reel intake.

- Relay: claims queued calls from the server (relay.py), turns a video into frames + a whisper transcript the same
  way reel analysis does (claude_client.py), asks `claude -p` on the subscription and posts the answer back.
- Intake: every INTAKE_SECONDS runs scripts/reel_intake.py, so every reel link sent to any Kronus group gets
  analysed into the mind map.

Reads WMV_CONTENT_URL and WMV_API_TOKEN from the environment or ~/.kronus/wmv-content.env.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..claude_client import ClaudeCodeClient, PreparedMedia, _media_block

log = logging.getLogger("wmv.agent")

ENV_FILE = Path("~/.kronus/wmv-content.env").expanduser()
REPO = Path(__file__).resolve().parents[3]
INTAKE_SCRIPT = REPO / "scripts/reel_intake.py"
INTAKE_SECONDS = 30 * 60
IDLE_POLL_SECONDS = 3.0
ERROR_BACKOFF_SECONDS = 30.0
WORKERS = 2

SCHEMA_NOTE = ("Reply with ONLY one JSON object, no prose and no code fences, that matches this JSON Schema "
               "(field names and types exactly):\n")


def load_settings() -> tuple[str, str]:
    env = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip().strip('"').strip("'")
    base = os.environ.get("WMV_CONTENT_URL") or env.get("WMV_CONTENT_URL", "")
    token = os.environ.get("WMV_API_TOKEN") or env.get("WMV_API_TOKEN", "")
    if not base or not token:
        raise SystemExit(f"Set WMV_CONTENT_URL and WMV_API_TOKEN (or put them in {ENV_FILE})")
    return base.rstrip("/") + "/", token


class RelayApi:
    def __init__(self, base: str, token: str):
        self.base, self.token = base, token

    def _request(self, method: str, path: str, body: dict | None = None, timeout: float = 60) -> bytes:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{self.base}api/relay/{path}", data=data, method=method,
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    def claim(self, agent: str) -> dict | None:
        return json.loads(self._request("POST", "claim", {"agent": agent}))["request"]

    def media(self, request_id: int, index: int, dest: Path) -> Path:
        dest.write_bytes(self._request("GET", f"{request_id}/media/{index}", timeout=600))
        return dest

    def answer(self, request_id: int, text: str | None = None, error: str | None = None) -> None:
        self._request("POST", f"{request_id}/answer", {"text": text, "error": error})


def build_prompt(request: dict, media: PreparedMedia | None) -> str:
    parts = []
    if media is not None:
        parts.append(_media_block(media))
    if request.get("system"):
        parts.append(f"Role: {request['system']}")
    parts.append(request["prompt"])
    if request.get("schema"):
        parts.append(SCHEMA_NOTE + json.dumps(request["schema"]))
    return "\n\n".join(parts)


def prepare_media(api: RelayApi, request: dict, work: Path, client: ClaudeCodeClient) -> PreparedMedia | None:
    """Download the request's media; a video becomes frames + transcript, images are read as they are."""
    if not request["media"]:
        return None
    images, prepared = [], None
    for item in request["media"]:
        suffix = ".mp4" if item["mime_type"].startswith("video/") else "." + item["mime_type"].split("/")[-1]
        path = api.media(request["id"], item["index"], work / f"media_{item['index']}{suffix}")
        if item["mime_type"].startswith("video/") and prepared is None:
            prepared = client.upload_video(str(path))
        else:
            images.append(path)
    if prepared is None:
        return PreparedMedia(work_dir=None, images=images)
    prepared.images.extend(images)
    return prepared


def handle(api: RelayApi, request: dict, client: ClaudeCodeClient | None = None) -> None:
    client = client or ClaudeCodeClient()
    work = Path(tempfile.mkdtemp(prefix=f"wmv-relay-{request['id']}-"))
    started = time.monotonic()
    media = None
    try:
        media = prepare_media(api, request, work, client)
        prompt = build_prompt(request, media)
        dirs = media.dirs if media else []
        text = client.run(prompt, dirs, dirs[0] if dirs else work, bool(dirs))
        api.answer(request["id"], text=text)
        log.info("answered %s #%s in %.0fs", request["label"], request["id"], time.monotonic() - started)
    except Exception as e:  # noqa: BLE001 — the server must hear about every failure
        log.exception("request #%s failed", request["id"])
        try:
            api.answer(request["id"], error=f"{type(e).__name__}: {e}"[:2000])
        except Exception:  # noqa: BLE001
            log.exception("could not report failure for #%s", request["id"])
    finally:
        if media is not None:
            client.delete_file(media)
        shutil.rmtree(work, ignore_errors=True)


def run_intake() -> None:
    if not INTAKE_SCRIPT.exists():
        return
    proc = subprocess.run([sys.executable, str(INTAKE_SCRIPT)], cwd=REPO, capture_output=True, text=True,
                          timeout=2 * 60 * 60)
    log.info("reel intake exit %s: %s", proc.returncode, (proc.stdout + proc.stderr).strip()[-1500:])


def intake_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            run_intake()
        except Exception:  # noqa: BLE001 — keep the agent alive
            log.exception("reel intake failed")
        stop.wait(INTAKE_SECONDS)


def serve(once: bool = False, intake: bool = True) -> None:
    base, token = load_settings()
    api = RelayApi(base, token)
    agent = f"{socket.gethostname()}:{os.getpid()}"
    stop = threading.Event()
    if intake and not once:
        threading.Thread(target=intake_loop, args=(stop,), name="reel-intake", daemon=True).start()
    log.info("WMV agent %s polling %s", agent, base)
    busy = threading.Semaphore(WORKERS)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        while True:
            busy.acquire()
            try:
                request = api.claim(agent)
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                busy.release()
                log.warning("server unreachable: %s", e)
                time.sleep(ERROR_BACKOFF_SECONDS)
                continue
            if request is None:
                busy.release()
                if once:
                    return
                time.sleep(IDLE_POLL_SECONDS)
                continue
            log.info("claimed %s #%s (%d media)", request["label"], request["id"], len(request["media"]))
            future = pool.submit(handle, api, request)
            future.add_done_callback(lambda _f: busy.release())
