#!/usr/bin/env python3
"""Carousel render worker (runs on Arpit's Mac): answers the Library's "Render" requests.

  python3 scripts/carousel_render_worker.py --once                  claim and render until the queue is empty, then exit
  python3 scripts/carousel_render_worker.py --loop                  the same, then sleep 20 s and poll again, forever
  python3 scripts/carousel_render_worker.py --sync-specs            upsert every specs/*.json into the site's database and upload the designs catalogue
  python3 scripts/carousel_render_worker.py --push ID CITY DESIGN   upload an already rendered folder from out/ (no render)

Reads WMV_CONTENT_URL (ends in /wmv/) and WMV_API_TOKEN from the environment or ~/.kronus/wmv-content.env.
The token is only ever sent as a Bearer header; it is never printed or logged.

Settings (environment variables, all optional):
  WMV_CAROUSEL_KIT            the kit folder (default ~/Desktop/WMV-AJ/AI_Video/wmv-hyperframes/carousels)
  WMV_CAROUSEL_RENDER_CMD     the renderer command template. Placeholders {kit} {id} {city} {design} {motion} {out} {spec};
                              {spec} is the spec downloaded from the site for the claimed request (what was edited on
                              the site), saved as <id>.<city>.json in a temp folder; when the site has none, the
                              local {kit}/specs file is used. The template is split into arguments first, never run
                              through a shell.
  WMV_CAROUSEL_DESIGNS_FILE   the designs catalogue to upload (default <kit>/designs/catalogue.json)

One request at a time. The kit folder is only read: renders go to a temp folder that is deleted afterwards.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

ENV_FILE = Path("~/.kronus/wmv-content.env").expanduser()
LOCK_FILE = Path("~/.kronus/carousel-render.lock").expanduser()
DEFAULT_KIT = "~/Desktop/WMV-AJ/AI_Video/wmv-hyperframes/carousels"
DEFAULT_RENDER_CMD = "python3 {kit}/render.py {spec} --styles {design} --motion {motion} --out {out}"
POLL_SECONDS = 20
RENDER_TIMEOUT_SECONDS = 18 * 60  # the server requeues a claim after 20 minutes
ERROR_TAIL_CHARS = 400
LINT_ERROR_CHARS = 1500
CHUNK_RETRIES = 3
RETRY_PAUSE_SECONDS = 2.0

SCRIPT_ID_RE = re.compile(r"^[a-z][0-9]{2}-[a-z0-9-]{1,60}$")
DESIGN_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
CITIES = ("dubai", "bangalore")
MOTIONS = ("none", "cover", "all")
UPLOAD_NAME_RE = re.compile(r"^(\d{2}|cover-[abcm])\.(jpg|mp4)$")
SPEC_FILE_RE = re.compile(r"^([a-z][0-9]{2}-[a-z0-9-]{1,60})\.(dubai|bangalore)\.json$")
MAX_JPG_BYTES = 6 * 1024 * 1024
MAX_MP4_BYTES = 12 * 1024 * 1024
MAX_UPLOAD_BYTES = 120 * 1024 * 1024
META_KEYS = ("title", "series", "shape", "mechanic", "angle", "pillar", "persona", "date_bound", "hooks", "caption",
             "hashtags", "alt", "facts_used", "media")


class WorkerError(RuntimeError):
    """A failure whose message is safe to show (and to send to the server as the request's error)."""


# ── Settings ──

def load_settings() -> tuple[str, str]:
    env: dict[str, str] = {}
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


def kit_dir() -> Path:
    return Path(os.environ.get("WMV_CAROUSEL_KIT", DEFAULT_KIT)).expanduser()


# ── Server API (urllib, no dependencies) ──

def short_reason(e: urllib.error.HTTPError) -> str:
    """One short line for an error answer: the server's JSON `detail`, or just the status text for an HTML page from a proxy."""
    raw = e.read(2000).decode("utf-8", "replace").strip()
    try:
        detail = json.loads(raw).get("detail")
        if isinstance(detail, str):
            return " ".join(detail.split())[:200]
    except (ValueError, AttributeError):
        pass
    return f"{e.reason or 'error'} (not from the app{', HTML page' if raw[:1] == '<' else ''})"


class Api:
    def __init__(self, base: str, token: str):
        self.base, self._token = base, token

    def _call(self, method: str, path: str, body: bytes | None = None, content_type: str = "application/json",
              timeout: float = 60) -> dict:
        req = urllib.request.Request(f"{self.base}api/carousel-worker/{path}", data=body, method=method,
                                     headers={"Authorization": f"Bearer {self._token}", "Content-Type": content_type})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise WorkerError(f"{method} {path} answered {e.code}: {short_reason(e)}") from None

    def _json(self, method: str, path: str, payload: object) -> dict:
        return self._call(method, path, json.dumps(payload).encode())

    def claim(self, worker: str) -> dict | None:
        return self._json("POST", "claim", {"worker": worker})["request"]

    def complete(self, request_id: int) -> None:
        self._call("POST", f"{request_id}/complete", b"{}")

    def fail(self, request_id: int, error: str) -> None:
        self._json("POST", f"{request_id}/fail", {"error": error})

    def put_spec(self, script_id: str, city: str, spec: object) -> None:
        self._json("PUT", f"specs/{script_id}/{city}", spec)

    def get_spec(self, script_id: str, city: str) -> dict | None:
        """The spec the site holds for (id, city), or None when it has none (a 404)."""
        try:
            return self._call("GET", f"specs/{script_id}/{city}")
        except WorkerError as e:
            if " answered 404" in str(e):
                return None
            raise

    def put_designs(self, catalogue: object) -> None:
        self._json("PUT", "designs", catalogue)

    def requeue_mine(self, worker: str) -> int:
        return self._json("POST", "requeue-mine", {"worker": worker})["requeued"]

    def upload(self, script_id: str, city: str, design: str, archive: bytes, meta: bytes) -> dict:
        """Chunked upload (every request body is at most 512 KB, so a proxy's body limit cannot refuse it)."""
        started = self._json("POST", "upload/start", {"script_id": script_id, "city": city, "design": design, "size": len(archive),
                                                     "sha256": hashlib.sha256(archive).hexdigest(), "meta": json.loads(meta)})
        uid, size = started["upload_id"], started["chunk_size"]
        chunks = [archive[i:i + size] for i in range(0, len(archive), size)]
        print(f"uploading {script_id} {city} {design}: {len(archive) / 1e6:.1f} MB in {len(chunks)} chunk(s)", flush=True)
        for index, chunk in enumerate(chunks):
            self._send_chunk(uid, index, chunk)
        return self._call("POST", f"upload/{uid}/finish", b"{}", timeout=300)

    def _send_chunk(self, uid: str, index: int, chunk: bytes) -> None:
        for attempt in range(1, CHUNK_RETRIES + 1):
            try:
                self._call("PUT", f"upload/{uid}/{index}", chunk, "application/octet-stream", timeout=120)
                return
            except (WorkerError, urllib.error.URLError, TimeoutError, OSError) as e:
                retryable = not isinstance(e, WorkerError) or " answered 413" in str(e)
                if not retryable or attempt == CHUNK_RETRIES:
                    raise WorkerError(f"chunk {index} failed after {attempt} attempt(s): {e}") from None
                time.sleep(RETRY_PAUSE_SECONDS)


# ── Rendering ──

def check_request(request: dict) -> tuple[str, str, str, str]:
    """The claimed request's parts, re-checked here as well: they end up in a command line."""
    sid, city, design, motion = (str(request.get(k, "")) for k in ("script_id", "city", "design", "motion"))
    if not (SCRIPT_ID_RE.match(sid) and city in CITIES and DESIGN_RE.match(design) and motion in MOTIONS):
        raise WorkerError(f"Refusing a request with unexpected values: {sid!r} {city!r} {design!r} {motion!r}")
    return sid, city, design, motion


def build_argv(template: str, kit: Path, sid: str, city: str, design: str, motion: str, out: Path,
               spec: Path | None = None) -> list[str]:
    """The renderer command as an argument list: split the template first, then fill each argument."""
    values = {"kit": str(kit), "id": sid, "city": city, "design": design, "motion": motion, "out": str(out),
              "spec": str(spec if spec is not None else kit / "specs" / f"{sid}.{city}.json")}
    argv = [token.format(**values) for token in shlex.split(template)]
    if shutil.which("caffeinate"):
        argv = ["caffeinate", "-i", *argv]  # keep the Mac awake while it renders
    return argv


def fetch_spec(api: Api, sid: str, city: str, folder: Path) -> tuple[Path, dict]:
    """The spec to render, saved as <folder>/<id>.<city>.json (the kit's lint wants that file name): the site's
    version (what was written or edited there), else the local kit file. WorkerError when neither exists."""
    spec = api.get_spec(sid, city)
    source = "the site"
    if spec is None:
        local = kit_dir() / "specs" / f"{sid}.{city}.json"
        if not local.is_file():
            raise WorkerError(f"No spec for {sid} {city} on the site or in {local.parent}")
        spec, source = json.loads(local.read_text(encoding="utf-8")), "the local kit"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{sid}.{city}.json"
    path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    print(f"rendering {sid} {city} from the spec on {source}", flush=True)
    return path, spec


def failure_text(stdout: str, stderr: str, code: int) -> str:
    """The renderer's failure for the request's error. A lint failure puts its findings on stdout and only a one-line
    verdict on stderr, so those findings (from the start) are what Arpit needs to see; other failures keep the tail."""
    out, err = stdout.strip(), stderr.strip()
    if "lint failed" in err and out:
        return f"lint failed: {out}"[:LINT_ERROR_CHARS]
    return (err or out or f"renderer exited {code}")[-ERROR_TAIL_CHARS:]


def run_render(request: dict, out: Path, spec_path: Path | None = None) -> None:
    sid, city, design, motion = check_request(request)
    argv = build_argv(os.environ.get("WMV_CAROUSEL_RENDER_CMD", DEFAULT_RENDER_CMD), kit_dir(), sid, city, design, motion,
                      out, spec_path)
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=RENDER_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise WorkerError("render timed out") from None
    except OSError as e:
        raise WorkerError(f"could not start the renderer: {e}") from None
    if proc.returncode:
        raise WorkerError(failure_text(proc.stdout, proc.stderr, proc.returncode))


def style_files(folder: Path) -> list[Path]:
    """The files of a style folder the server accepts (the renderer also leaves contact sheets and so on)."""
    return sorted(p for p in folder.iterdir() if p.is_file() and not p.is_symlink() and UPLOAD_NAME_RE.match(p.name))


def pack_style(folder: Path) -> bytes:
    files = style_files(folder)
    if not any(p.name == "01.jpg" for p in files):
        raise WorkerError(f"The renderer wrote no 01.jpg in {folder.name}")
    total = 0
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:  # JPEGs and MP4s do not compress
        for path in files:
            size = path.stat().st_size
            if size > (MAX_JPG_BYTES if path.suffix == ".jpg" else MAX_MP4_BYTES):
                raise WorkerError(f"{path.name} is {size // 1024} KB, over the server's limit")
            total += size
            zf.write(path, path.name)
    if total > MAX_UPLOAD_BYTES:
        raise WorkerError("The style folder is over the 120 MB upload limit")
    return buf.getvalue()


def meta_for(city_dir: Path, sid: str, city: str, design: str, slides: int, spec: dict) -> bytes:
    """The renderer's meta.json for this carousel, or one built from the spec when the renderer wrote none."""
    path = city_dir / "meta.json"
    if path.is_file():
        return path.read_bytes()
    meta = {k: spec[k] for k in META_KEYS if k in spec}
    return json.dumps({**meta, "id": sid, "city": city, "styles": [design], "slide_counts": {design: slides}}).encode()


def upload_folder(api: Api, sid: str, city: str, design: str, city_dir: Path, spec: dict | None = None) -> dict:
    folder = city_dir / design
    if not folder.is_dir():
        raise WorkerError(f"No rendered folder at {folder}")
    slides = sum(1 for p in style_files(folder) if re.fullmatch(r"\d{2}\.jpg", p.name))
    if spec is None:  # --push of a folder rendered earlier: the spec the site holds, else the local kit file
        spec = api.get_spec(sid, city) or json.loads(
            (kit_dir() / "specs" / f"{sid}.{city}.json").read_text(encoding="utf-8"))
    return api.upload(sid, city, design, pack_style(folder), meta_for(city_dir, sid, city, design, slides, spec))


MAX_SLIDES = 11  # the kit's lint limit (SPEC.md)


def add_explainers(spec_path: Path | None, spec: dict) -> dict:
    """Put the two shared explainer slides ("How it works", "What gets read") into a spec written on the site, as the
    kit's add_explainer.py does for hand-written specs (client ask: every carousel carries them). Only the temp copy
    changes. Skipped when the kit has no such script, the spec already has them, or they would not fit."""
    script = kit_dir() / "designs" / "_motion" / "add_explainer.py"
    slides = spec.get("slides") if isinstance(spec, dict) else None
    if spec_path is None or not script.is_file() or not isinstance(slides, list):
        return spec
    if any(isinstance(s, dict) and s.get("explainer") for s in slides) or len(slides) + 2 > MAX_SLIDES:
        return spec
    if not any(isinstance(s, dict) and s.get("layout") == "recap" for s in slides):
        return spec
    done = subprocess.run([sys.executable, str(script), str(spec_path)], capture_output=True, text=True, timeout=60, check=False)
    if done.returncode != 0:
        print(f"explainer slides not added: {done.stderr.strip()[-200:]}", file=sys.stderr, flush=True)
        return spec
    return json.loads(spec_path.read_text(encoding="utf-8"))


def handle(api: Api, request: dict) -> None:
    """Render one claimed request, upload it, and tell the server how it went."""
    tmp = Path(tempfile.mkdtemp(prefix=f"wmv-carousel-{request.get('id', 'x')}-"))
    try:
        sid, city, design, _motion = check_request(request)
        spec_path, spec = fetch_spec(api, sid, city, tmp / "spec")
        spec = add_explainers(spec_path, spec)
        run_render(request, tmp, spec_path)
        upload_folder(api, sid, city, design, tmp / sid / city, spec)
        api.complete(request["id"])
        print(f"done #{request['id']}: {sid} {city} {design} ({request['motion']})", flush=True)
    except Exception as e:  # noqa: BLE001 — the server must hear about every failure
        message = (str(e) or type(e).__name__)[-LINT_ERROR_CHARS:]
        print(f"failed #{request.get('id')}: {message}", file=sys.stderr, flush=True)
        try:
            api.fail(request["id"], message)
        except WorkerError as err:
            print(f"could not report the failure: {err}", file=sys.stderr, flush=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── Modes ──

def drain(api: Api, worker: str) -> int:
    """Claim and render until nothing is queued. Returns how many requests were handled."""
    handled = 0
    while (request := api.claim(worker)) is not None:
        handle(api, request)
        handled += 1
    return handled


def sync_specs(api: Api) -> int:
    kit = kit_dir()
    sent = 0
    for path in sorted((kit / "specs").glob("*.json")):
        match = SPEC_FILE_RE.match(path.name)
        if not match:
            print(f"skip {path.name}: not <id>.<city>.json", file=sys.stderr)
            continue
        api.put_spec(match.group(1), match.group(2), json.loads(path.read_text(encoding="utf-8")))
        sent += 1
    print(f"uploaded {sent} spec file(s)")
    catalogue = Path(os.environ.get("WMV_CAROUSEL_DESIGNS_FILE", kit / "designs" / "catalogue.json")).expanduser()
    if catalogue.is_file():
        api.put_designs(json.loads(catalogue.read_text(encoding="utf-8")))
        print(f"uploaded the designs catalogue ({catalogue.name})")
    else:
        print(f"no designs catalogue at {catalogue}; the page lists the designs it has seen rendered", file=sys.stderr)
    return sent


def push(api: Api, sid: str, city: str, design: str) -> dict:
    if not (SCRIPT_ID_RE.match(sid) and city in CITIES and DESIGN_RE.match(design)):
        raise WorkerError("Bad id, city or design")
    result = upload_folder(api, sid, city, design, kit_dir() / "out" / sid / city)
    print(f"uploaded {sid} {city} {design}: {result.get('files')} files, {result.get('bytes')} bytes")
    return result


def single_instance() -> object:
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    handle_ = LOCK_FILE.open("w")
    try:
        fcntl.flock(handle_, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("Another carousel render worker is already running") from None
    return handle_  # keep a reference: the lock is released when the process exits


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Render the Library's carousel requests on this Mac.")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="render everything queued, then exit")
    mode.add_argument("--loop", action="store_true", help=f"keep polling every {POLL_SECONDS} s")
    mode.add_argument("--sync-specs", action="store_true", help="upload specs/*.json and the designs catalogue")
    mode.add_argument("--push", nargs=3, metavar=("ID", "CITY", "DESIGN"), help="upload an already rendered folder from out/")
    args = ap.parse_args(argv)
    api = Api(*load_settings())
    worker = socket.gethostname()  # stable: the lock file means only one copy runs, so --once/--loop can release its own stale claims
    try:
        if args.sync_specs:
            sync_specs(api)
        elif args.push:
            push(api, *args.push)
        else:
            lock = single_instance()  # noqa: F841
            released = api.requeue_mine(worker)
            if released:
                print(f"released {released} request(s) left rendering by an earlier run", flush=True)
            while True:
                try:
                    drain(api, worker)
                except (WorkerError, urllib.error.URLError, TimeoutError, OSError) as e:
                    print(f"server unreachable or refused: {e}", file=sys.stderr, flush=True)
                    if args.once:
                        return 1
                if args.once:
                    return 0
                time.sleep(POLL_SECONDS)
    except WorkerError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
