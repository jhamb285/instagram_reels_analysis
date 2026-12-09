#!/usr/bin/env python3
"""WMV video builder (runs on Arpit's Mac): claims one build from the site and does one step of it.

  python3 scripts/wmv_builder.py --once                          claim one build, do its step, exit (default; launchd runs this)
  python3 scripts/wmv_builder.py --loop --interval 180           the same, every 180 s, forever
  python3 scripts/wmv_builder.py --dry-run --build-file b.json   print the plan for a build given as JSON; claims and touches nothing
  python3 scripts/wmv_builder.py --project <path>                the wmv-hyperframes folder (default ~/Desktop/WMV-AJ/AI_Video/wmv-hyperframes)

The server contract is docs/builder-api.md. Reads WMV_CONTENT_URL (ends in /wmv/) and WMV_API_TOKEN from the environment or
~/.kronus/wmv-content.env. The token is only ever sent as a Bearer header; it is never printed or logged.

Two paths per build (the server picks): `voice` (scripted, no AI) and `ai` (headless Claude with scripts/wmv_builder_brief.md).
Every build has two steps, `storyboard` then (after the owner approves on the site) `render`; a rejected build gets a `rollback` step.
All external commands go through one injectable runner (`Runner`), so tests never run real tools.
"""
from __future__ import annotations

import argparse
import atexit
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

ENV_FILE = Path("~/.kronus/wmv-content.env").expanduser()
STATE_ROOT = Path("~/.kronus/wmv-builder").expanduser()
LOG_FILE = Path("~/.kronus/wmv-builder.log").expanduser()
INSTANCE_LOCK = Path("~/.kronus/wmv-builder.lock").expanduser()
HF_LOCK = Path("/tmp/wmv-hf.lock")
DEFAULT_PROJECT = "~/Desktop/WMV-AJ/AI_Video/wmv-hyperframes"
BRIEF_FILE = Path(__file__).resolve().with_name("wmv_builder_brief.md")
CAROUSEL_BRIEF_FILE = Path(__file__).resolve().with_name("wmv_carousel_brief.md")
# Reels Kronus has downloaded (<shortcode>.mp4): the source of "Match the reference reel" builds.
REFERENCE_DIR = Path(__file__).resolve().parents[1] / "videos"

HF_PIN = "hyperframes@0.8.104"
MIN_FREE_BYTES = 1 * 1024 ** 3
HF_LOCK_STALE_SECONDS = 30 * 60
HF_LOCK_WAIT_SECONDS = 15 * 60
AI_TIMEOUT_SECONDS = 45 * 60
STEP_TIMEOUT_SECONDS = 40 * 60
HEARTBEAT_SECONDS = 60
CHUNK_BYTES = 512 * 1024
CHUNK_RETRIES = 3
RETRY_PAUSE_SECONDS = 2.0
TAIL_CHARS = 2000
ERROR_CHARS = 300
DURATION_TOLERANCE = 0.15
SHEET_ROWS = 4
MAX_SHEETS = 3
FRAME_SIZE = (1080, 1920)

STEPS = ("storyboard", "render", "rollback")
PATHS = ("voice", "ai", "direct", "match")
MATCH_PATH = "match"  # a carousel made from a picture-led reference: generate its pictures, render, upload
STUDIO_ID_RE = re.compile(r"^[a-ix][0-9]{2}-[a-z0-9]+(?:-[a-z0-9]+)*$")
DESIGN_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
SHORTCODE_RE = re.compile(r"^[A-Za-z0-9_-]{5,40}$")
IMAGE_PROVIDERS = ("higgsfield", "google")
BALANCE_RE = re.compile(r"balance:\s*([0-9]+(?:\.[0-9]+)?)", re.I)
CITIES = ("dubai", "bangalore")
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
HOOK_RE = re.compile(r"^[A-Za-z]$")
TARGET_RE = re.compile(r"^(line (\d{1,3})|hook ([A-Za-z]))$")
RESULT_RE = re.compile(r"^BUILDER_RESULT (\{.*\})\s*$", re.M)
NESTED_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "ANTHROPIC_API_KEY")
# Vox2 voices are Kokoro while the ElevenLabs free quota is spent (videos/WMV_Vox2/README.md); drop once credits are back.
VOX2_VO_ARGS = ("--engine", "kokoro")
CAROUSEL_MSG = "carousels still render through the carousel worker"


class BuilderError(RuntimeError):
    """A failure whose message is safe to show (and to send to the server as the build's error)."""


class Cancelled(BuilderError):
    """The owner cancelled the build (heartbeat answered cancelled)."""


class Superseded(BuilderError):
    """The server no longer holds this claim (409): drop the build without further calls."""


class Busy(BuilderError):
    """Another heavy job holds /tmp/wmv-hf.lock."""


# ── Logging ──

_TAIL: list[str] = []
_SECRETS: list[str] = []


def scrub(text: str) -> str:
    for secret in _SECRETS:
        if secret:
            text = text.replace(secret, "***")
    return text


def log(msg: str) -> None:
    line = scrub(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}")
    print(line, flush=True)
    _TAIL.append(line)
    del _TAIL[:-40]
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def log_tail() -> str:
    return "\n".join(_TAIL)[-TAIL_CHARS:]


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
    _SECRETS.append(token)
    return base.rstrip("/") + "/", token


# ── Server API ──

def short_reason(e: urllib.error.HTTPError) -> str:
    raw = e.read(2000).decode("utf-8", "replace").strip()
    try:
        detail = json.loads(raw).get("detail")
        if isinstance(detail, str):
            return " ".join(detail.split())[:200]
    except (ValueError, AttributeError):
        pass
    return f"{e.reason or 'error'} (not from the app)"


class Api:
    def __init__(self, base: str, token: str):
        self.base, self._token = base, token

    def _call(self, method: str, path: str, body: bytes | None = None, content_type: str = "application/json",
              timeout: float = 60) -> dict | None:
        req = urllib.request.Request(f"{self.base}api/builds/{path}", data=body, method=method,
                                     headers={"Authorization": f"Bearer {self._token}", "Content-Type": content_type})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 204:
                    return None
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code == 409:
                raise Superseded(f"{method} {path}: the server no longer holds this claim") from None
            raise BuilderError(f"{method} {path} answered {e.code}: {short_reason(e)}") from None

    def _json(self, method: str, path: str, payload: object) -> dict | None:
        return self._call(method, path, json.dumps(payload).encode())

    def limits(self) -> dict:
        return self._call("GET", "limits") or {}

    def claim(self, worker: str) -> dict | None:
        answer = self._json("POST", "claim", {"worker": worker})
        return (answer or {}).get("build")

    def heartbeat(self, build_id: int, stage: str, tail: str) -> bool:
        answer = self._json("POST", f"{build_id}/heartbeat", {"stage": stage, "log_tail": tail}) or {}
        return bool(answer.get("cancelled"))

    def storyboard(self, build_id: int, option: str, title: str, note: str, files: list[str]) -> None:
        self._json("POST", f"{build_id}/storyboard", {"option": option, "title": title, "note": note, "files": files})

    def video(self, build_id: int, name: str, city: str, duration_s: float, project_dir: str | None = None) -> dict:
        body = {"file": name, "city": city, "duration_s": round(duration_s, 2)}
        if project_dir:
            body["project_dir"] = project_dir
        return self._json("POST", f"{build_id}/video", body) or {}

    def carousel(self, build_id: int, studio_id: str, city: str, design: str, credits_left: float | None = None) -> dict:
        body: dict = {"studio_id": studio_id, "city": city, "design": design}
        if credits_left is not None:
            body["credits_left"] = credits_left
        return self._json("POST", f"{build_id}/carousel", body) or {}

    def studio(self) -> object:
        """The carousel worker's client (spec and slide uploads go through its routes), with this builder's login."""
        return carousel_worker().Api(self.base, self._token)

    def finish(self, build_id: int, status: str, error: str = "") -> None:
        self._json("POST", f"{build_id}/finish", {"status": status, "error": error[:ERROR_CHARS]})

    def upload(self, build_id: int, path: Path, name: str | None = None) -> dict:
        """Chunked upload (every request body is at most 512 KiB). Chunk i holds bytes [i*chunk_size, (i+1)*chunk_size)."""
        name = name or path.name
        size = path.stat().st_size
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for block in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(block)
        started = self._json("POST", f"{build_id}/files/{name}/start", {"size": size, "sha256": digest.hexdigest()}) or {}
        uid = started["upload_id"]
        chunk = max(1, min(int(started.get("chunk_size") or CHUNK_BYTES), CHUNK_BYTES))
        count = max(1, -(-size // chunk))
        log(f"uploading {name}: {size / 1e6:.1f} MB in {count} chunk(s)")
        with path.open("rb") as fh:
            for index in range(count):
                fh.seek(index * chunk)
                self._send_chunk(build_id, name, uid, index, fh.read(chunk))
        return self._call("POST", f"{build_id}/files/{name}/{uid}/finish", b"{}", timeout=300) or {}

    def _send_chunk(self, build_id: int, name: str, uid: str, index: int, data: bytes) -> None:
        for attempt in range(1, CHUNK_RETRIES + 1):
            try:
                self._call("PUT", f"{build_id}/files/{name}/{uid}/{index}", data, "application/octet-stream", timeout=120)
                return
            except (BuilderError, urllib.error.URLError, TimeoutError, OSError) as e:
                if isinstance(e, Superseded):
                    raise
                retryable = not isinstance(e, BuilderError) or " answered 413" in str(e)
                if not retryable or attempt == CHUNK_RETRIES:
                    raise BuilderError(f"chunk {index} of {name} failed after {attempt} attempt(s): {e}") from None
                time.sleep(RETRY_PAUSE_SECONDS)


def carousel_worker():  # noqa: ANN201
    """scripts/carousel_render_worker.py as a module: its upload code is reused, so slides reach the site one way only."""
    import importlib.util

    name = "carousel_render_worker"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().with_name(f"{name}.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


# ── Command runner (the only place that starts processes) ──

@dataclass
class Result:
    returncode: int
    stdout: str = ""


class Runner:
    """Runs one command; heartbeats every 60 s while it runs; kills it on timeout or when the heartbeat says cancel."""

    def __init__(self, tick: Callable[[str], None] | None = None):
        self.tick = tick

    def __call__(self, argv: list[str], cwd: Path | None = None, env: dict[str, str] | None = None,
                 timeout: float = STEP_TIMEOUT_SECONDS, stage: str = "", input_text: str | None = None) -> Result:
        full_env = {k: v for k, v in os.environ.items() if k not in NESTED_ENV}
        full_env.update(env or {})
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as stdin:
            if input_text is not None:
                stdin.write(input_text.encode())
                stdin.seek(0)
            try:
                proc = subprocess.Popen(argv, cwd=str(cwd) if cwd else None, env=full_env, stdin=stdin if input_text is not None else subprocess.DEVNULL,
                                        stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
            except OSError as e:
                raise BuilderError(f"could not start {argv[0]}: {e}") from None
            self._wait(proc, timeout, stage, argv[0])
            out.seek(0)
            return Result(proc.returncode, out.read().decode("utf-8", "replace")[-200_000:])

    def _wait(self, proc: subprocess.Popen, timeout: float, stage: str, name: str) -> None:
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    proc.wait(timeout=HEARTBEAT_SECONDS)
                    return
                except subprocess.TimeoutExpired:
                    pass
                if time.monotonic() > deadline:
                    raise BuilderError(f"{name} timed out after {int(timeout // 60)} minutes")
                if self.tick:
                    self.tick(stage)
        except BaseException:
            self._kill(proc)
            raise

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
        except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def run_ok(run: Callable[..., Result], argv: list[str], what: str, **kw: object) -> Result:
    res = run(argv, **kw)
    if res.returncode:
        raise BuilderError(f"{what} failed (exit {res.returncode}): {' '.join(res.stdout.strip().splitlines()[-3:])[-ERROR_CHARS:]}")
    return res


# ── Guards ──

def single_instance(path: Path = INSTANCE_LOCK) -> object | None:
    """flock + pid file. None when another builder is running."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = path.open("a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def disk_free(path: str = "/") -> int:
    return shutil.disk_usage(path).free


class HfLock:
    """/tmp/wmv-hf.lock: a directory lock (mkdir to take, rmdir to release), shared with scripts/hf-serial.sh."""

    def __init__(self, run: Callable[..., Result], path: Path = HF_LOCK, stale_after: float = HF_LOCK_STALE_SECONDS,
                 now: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep):
        self.run, self.path, self.stale_after, self.now, self.sleep = run, path, stale_after, now, sleep
        self.held = False

    def heavy_running(self) -> bool:
        res = self.run(["pgrep", "-f", f"chrome-headless-shell|{HF_PIN} render"], stage="lock-check")
        return res.returncode == 0

    def is_stale(self) -> bool:
        try:
            age = self.now() - self.path.stat().st_mtime
        except OSError:
            return False
        return age > self.stale_after and not self.heavy_running()

    def busy(self) -> bool:
        """True when another job holds the lock (a stale one does not count)."""
        return self.path.exists() and not self.is_stale()

    def try_acquire(self) -> bool:
        for _ in range(2):
            try:
                os.mkdir(self.path)
                self.held = True
                return True
            except FileExistsError:
                if not self.is_stale():
                    return False
                log(f"taking over a stale lock {self.path}")
                self.release_path()
        return False

    def release_path(self) -> None:
        try:
            os.rmdir(self.path)
        except OSError:
            pass

    def acquire(self, wait_s: float = HF_LOCK_WAIT_SECONDS) -> None:
        waited = 0.0
        while not self.try_acquire():
            if waited >= wait_s:
                raise Busy("another heavy job (a render or snapshot) is running; try again later")
            self.sleep(10)
            waited += 10

    def release(self) -> None:
        if self.held:
            self.held = False
            self.release_path()

    def __enter__(self) -> "HfLock":
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


# ── Build input checks and small helpers ──

def check_build(build: dict) -> None:
    """Re-check what ends up in a command line or a path."""
    if not isinstance(build.get("id"), int):
        raise BuilderError("build has no integer id")
    if build.get("step") not in STEPS or build.get("path") not in PATHS:
        raise BuilderError(f"unexpected step/path: {build.get('step')!r} {build.get('path')!r}")
    script, piece = build.get("script") or {}, build.get("piece") or {}
    if (build.get("path") == MATCH_PATH) != (build.get("kind") == "carousel"):
        raise BuilderError(CAROUSEL_MSG if build.get("kind") == "carousel" else "the match path is for carousels only")
    if build.get("kind") == "carousel":
        check_carousel(build)
    key, pdir = script.get("build_key"), script.get("project_dir")
    if key is not None and not KEY_RE.match(str(key)):
        raise BuilderError(f"unexpected build_key {key!r}")
    if pdir is not None and (str(pdir).startswith("/") or ".." in Path(str(pdir)).parts):
        raise BuilderError(f"unexpected project_dir {pdir!r}")
    if piece and (piece.get("city", "dubai") not in CITIES or not KEY_RE.match(str(piece.get("key", "")))):
        raise BuilderError("unexpected piece")
    if piece.get("hook_id") and not HOOK_RE.match(str(piece["hook_id"])):
        raise BuilderError("unexpected hook_id")
    for change in build.get("changes") or []:
        if not TARGET_RE.match(str(change.get("target", ""))):
            raise BuilderError(f"unexpected change target {change.get('target')!r}")


def check_carousel(build: dict) -> None:
    """A carousel build's own values: they become folder names, file names and command arguments."""
    script, car, ref = build.get("script") or {}, build.get("carousel") or {}, build.get("reference") or {}
    if not STUDIO_ID_RE.match(str(script.get("studio_id") or "")):
        raise BuilderError(f"unexpected carousel id {script.get('studio_id')!r}")
    if car.get("city") not in CITIES or not DESIGN_RE.match(str(car.get("design") or "")):
        raise BuilderError("unexpected carousel city or design")
    if not isinstance(script.get("spec"), dict) or not isinstance(script["spec"].get("slides"), list):
        raise BuilderError("the build carries no carousel spec")
    if not SHORTCODE_RE.match(str(ref.get("shortcode") or "")):
        raise BuilderError("the build has no usable reference post")
    images = build.get("images") or {}
    if images.get("provider", "higgsfield") not in IMAGE_PROVIDERS or not isinstance(images.get("cap", 24), int):
        raise BuilderError("unexpected image settings")


def build_city(build: dict) -> str:
    if build.get("kind") == "carousel":
        return (build.get("carousel") or {}).get("city") or "dubai"
    return (build.get("piece") or {}).get("city") or "dubai"


def output_stem(build: dict) -> str:
    piece = build.get("piece")
    if piece:
        return piece["key"]
    return f"{(build.get('script') or {}).get('build_key') or 'new'}_{build_city(build)}"


def final_name(build: dict) -> str:
    return f"{output_stem(build)}_r{build['id']}.mp4"


def find_finished(root: Path, key: str) -> Path | None:
    """The existing finished MP4 of a piece: videos/renders/**/<key>.mp4 (or .master.mp4), newest first, never a raw."""
    found = [p for pat in (f"{key}.mp4", f"{key}.master.mp4") for p in (root / "videos" / "renders").rglob(pat)
             if "raw" not in p.parts and not p.name.endswith(".raw.mp4")]
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: object, indent: int | None = 1) -> None:
    """Atomic write; indent 1 + unescaped unicode + trailing newline matches the formatting of vo-scripts.json."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=indent, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ── Voice path: applying changes to the vo-scripts.json entry ──

def draft_line(build: dict, n: int) -> dict:
    for line in ((build.get("script") or {}).get("draft") or {}).get("lines") or []:
        if line.get("n") == n:
            return line
    return {}


def set_spoken(item: dict, say: str, caption: str | None) -> None:
    """`text` is the caption (token form when the draft has one), `say` the spoken form (only when it differs or already exists)."""
    text = caption if caption else say
    item["text"] = text
    if "say" in item or text != say:
        item["say"] = say


def set_voiced(item: dict, voiced: bool) -> None:
    if voiced:
        item.pop("vo", None)
    else:
        item["vo"] = False


def apply_change(entry: dict, build: dict, change: dict) -> None:
    field_, after = change.get("field"), change.get("after")
    m = TARGET_RE.match(change["target"])
    if field_ not in ("say", "voiced"):
        raise BuilderError(f"{change['target']} {field_} needs the ai path, not voice")
    if m.group(2):
        n = int(m.group(2))
        index = int(draft_line(build, n).get("script_line") or n) - 1
        lines = entry.get("lines") or []
        if not 0 <= index < len(lines):
            raise BuilderError(f"line {n} does not exist in the entry (it has {len(lines)} lines)")
        item, caption = lines[index], draft_line(build, n).get("caption")
    else:
        hook = (entry.get("hooks") or {}).get(m.group(3).lower())
        if not hook or not hook.get("lines"):
            raise BuilderError(f"hook {m.group(3)} does not exist in the entry")
        item, caption = hook["lines"][0], None
    if field_ == "say":
        set_spoken(item, str(after), caption)
    else:
        set_voiced(item, bool(after))


def apply_changes(entry: dict, build: dict) -> None:
    for change in build.get("changes") or []:
        apply_change(entry, build, change)


def changed_beats(entry: dict, build: dict) -> list[tuple[str, float]]:
    """(project-part, midpoint seconds) of every changed line or hook: 'base' or 'hook-x'. Uses the draft's at/dur, else the entry's at/by."""
    beats: list[tuple[str, float]] = []
    for change in build.get("changes") or []:
        m = TARGET_RE.match(change["target"])
        if m.group(2):
            n = int(m.group(2))
            d = draft_line(build, n)
            item = (entry.get("lines") or [{}])[min(int(d.get("script_line") or n) - 1, len(entry.get("lines") or [{}]) - 1)]
            at = d.get("at") if isinstance(d.get("at"), (int, float)) else item.get("at")
            dur = d.get("dur") if isinstance(d.get("dur"), (int, float)) else (item.get("by", 0) - (item.get("at") or 0))
            part = "base"
        else:
            part = f"hook-{m.group(3).lower()}"
            item = ((entry.get("hooks") or {}).get(m.group(3).lower()) or {}).get("lines", [{}])[0]
            at, dur = item.get("at"), item.get("by", 0) - (item.get("at") or 0)
        if isinstance(at, (int, float)):
            beats.append((part, round(float(at) + max(float(dur or 0), 0.0) / 2, 2)))
    return sorted(set(beats), key=lambda b: (b[0], b[1]))


# ── Voice path: commands ──

@dataclass
class Step:
    stage: str
    argv: list[str]
    cwd: Path
    env: dict[str, str] = field(default_factory=dict)

    def describe(self) -> str:
        env = " ".join(f"{k}={v}" for k, v in self.env.items())
        return f"[{self.stage}] (cd {self.cwd}) {env + ' ' if env else ''}{' '.join(self.argv)}"


def vo_steps(root: Path, build: dict) -> list[Step]:
    """build-vo for what changed, then the family follow-up by key prefix."""
    key, city = build["script"]["build_key"], build_city(build)
    extra = list(VOX2_VO_ARGS) if key.startswith("vox2-") else []
    keys: list[str] = []
    for change in build.get("changes") or []:
        m = TARGET_RE.match(change["target"])
        k = key if m.group(2) else f"{key}:{m.group(3).lower()}"
        if k not in keys:
            keys.append(k)
    steps = [Step("build-vo", ["node", "scripts/build-vo.mjs", k, "--city", city, *extra], root) for k in keys]
    if key.startswith("vox2-"):
        short = key[len("vox2-"):]
        steps += [Step("sync-words", ["node", "videos/WMV_Vox2/sync-words.mjs", short], root),
                  Step("add-sfx", ["node", "videos/WMV_Vox2/_kit/add-sfx.mjs", short], root)]
    elif key == "vox-myth-monday":
        steps.append(Step("sync-vo", ["node", "videos/WMV_Vox/sync-vo.mjs"], root))
    return steps


def project_path(root: Path, build: dict, entry: dict) -> Path:
    city_dir = (entry.get("city_dirs") or {}).get(build_city(build))
    return root / "videos" / city_dir if city_dir else root / build["script"]["project_dir"]


def backup_targets(root: Path, build: dict, entry: dict) -> list[Path]:
    """Files and folders build-vo and its follow-ups rewrite; they are copied before anything runs."""
    proj = project_path(root, build, entry)
    rels = ["index.html", "compositions/vo-captions.html", "words.js", "audio/vo"]
    paths = [proj / r for r in rels]
    for sub in sorted((proj / "hooks").glob("*")) if (proj / "hooks").is_dir() else []:
        paths += [sub / "index.html", sub / "compositions" / "vo-captions.html", sub / "words.js", sub / "audio" / "vo"]
    if build["script"]["build_key"] == "vox-myth-monday":
        base = root / "videos" / "WMV_Vox"
        paths += [base / s / r for s in "ABC" for r in ("index.html", "compositions/vo-captions.html")] + [base / "vo-words.json"]
    return [p for p in dict.fromkeys(paths)]


@dataclass
class RenderPlan:
    steps: list[Step]
    produced: Path
    mastered: bool
    removals: list[Path] = field(default_factory=list)


def plan_voice_render(root: Path, build: dict, entry: dict, work: Path) -> RenderPlan:
    key, city, bid = build["script"]["build_key"], build_city(build), build["id"]
    piece = build.get("piece") or {}
    stem = output_stem(build)
    hook = (piece.get("hook_id") or "").lower() if piece.get("cut") == "hook" else ""
    line_changes = any(c["target"].startswith("line") for c in build.get("changes") or [])
    if hook and key.startswith("vox2-"):
        return plan_vox2_hook(root, key[len("vox2-"):], hook, city, line_changes)
    if hook:
        return plan_motion_hook(root, key, entry, hook, city, line_changes)
    raw, final = work / f"{stem}_r{bid}.raw.mp4", work / f"{stem}_r{bid}.mp4"
    proj = project_path(root, build, entry)
    render = Step("render", ["caffeinate", "-i", "npx", "--yes", f"{HF_PIN}", "render", ".", "--output", str(raw), "--workers", "2",
                             "--variables", json.dumps({"city": city})], proj, {"HF_CAPTURE_PARALLEL_STREAM": "true"})
    master = Step("master", ["npm", "run", "master", "--", str(raw), str(final)], root)
    return RenderPlan([render, master], final, False)


def plan_motion_hook(root: Path, key: str, entry: dict, x: str, city: str, base_changed: bool) -> RenderPlan:
    name = str(entry.get("dir", key)).replace("/", "_")
    if key == "10":
        name = "WMV_Motion_10_v4-maxtype"
    renders = root / "videos" / "renders"
    base_raw = renders / "raw" / f"{name}_{city}.raw.mp4"
    stages = ["hook", "cut"] if (base_raw.exists() and not base_changed) else ["base", "hook", "cut"]
    steps = [Step(f"hook-cut-{s}", ["caffeinate", "-i", "scripts/build-hook-cuts.sh", key, x, s], root, {"CITY": city}) for s in stages]
    return RenderPlan(steps, renders / "hooks" / f"{name}_{city}_hook{x.upper()}.mp4", True)


def plan_vox2_hook(root: Path, short: str, x: str, city: str, base_changed: bool) -> RenderPlan:
    if city != "dubai":
        raise BuilderError("Vox2 hook cuts are built for Dubai only (the cut script is Dubai-only)")
    out = root / "videos" / "renders" / "vox2"
    removals = [out / "parts" / f"{short}_hook{x}.mp4"] + ([out / "parts" / f"{short}_body.mp4"] if base_changed else [])
    # the script skips parts that exist, so stale parts are removed first
    step = Step("vox2-hook-cuts", ["caffeinate", "-i", "videos/WMV_Vox2/_kit/build-hook-cuts.sh"], root)
    return RenderPlan([step], out / f"WMV_Vox2_{short}_{city}_hook{x.upper()}.mp4", True, removals)


# ── ffprobe checks ──

def probe_steps(path: Path) -> list[str]:
    return ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)]


def check_probe(info: dict, before_s: float | None) -> float:
    """Raises on a wrong size, frame rate, missing audio or a duration more than 15% off. Returns the duration."""
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise BuilderError("the render has no video stream")
    if (video.get("width"), video.get("height")) != FRAME_SIZE:
        raise BuilderError(f"the render is {video.get('width')}x{video.get('height')}, not 1080x1920")
    num, _, den = str(video.get("r_frame_rate", "0/1")).partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 0.0
    if abs(fps - 30) > 0.01:
        raise BuilderError(f"the render is {fps:.2f} fps, not 30")
    if not any(s.get("codec_type") == "audio" for s in streams):
        raise BuilderError("the render has no audio")
    duration = float((info.get("format") or {}).get("duration") or video.get("duration") or 0)
    if before_s and abs(duration - before_s) / before_s > DURATION_TOLERANCE:
        raise BuilderError(f"duration {duration:.1f}s is more than 15% away from the old {before_s:.1f}s")
    return duration


# ── Contact sheet ──

def sheet_command(rows: list[tuple[Path | None, Path]], out: Path) -> list[str]:
    """ffmpeg: each row is before | after at 360x640, rows stacked. A missing before frame becomes a black tile."""
    argv = ["ffmpeg", "-v", "error"]
    chains: list[str] = []
    idx = 0
    for r, (before, after) in enumerate(rows):
        for img in (before, after):
            if img is None:
                argv += ["-f", "lavfi", "-i", "color=c=black:s=360x640:d=1"]
            else:
                argv += ["-i", str(img)]
        chains.append(f"[{idx}:v]scale=360:640[b{r}];[{idx + 1}:v]scale=360:640[a{r}];[b{r}][a{r}]hstack=inputs=2[r{r}]")
        idx += 2
    last = "[r0]" if len(rows) == 1 else "".join(f"[r{r}]" for r in range(len(rows))) + f"vstack=inputs={len(rows)}[sheet]"
    graph = ";".join(chains + ([] if len(rows) == 1 else [last]))
    label = "[r0]" if len(rows) == 1 else "[sheet]"
    return argv + ["-filter_complex", graph, "-map", label, "-frames:v", "1", "-q:v", "3", "-y", str(out)]


# ── The builder ──

@dataclass
class Options:
    root: Path
    worker: str = field(default_factory=socket.gethostname)
    state_root: Path = STATE_ROOT
    brief_file: Path = BRIEF_FILE
    claude_bin: str = "claude"
    claude_model: str = "opus"
    lock_wait_s: float = HF_LOCK_WAIT_SECONDS
    reference_dir: Path = REFERENCE_DIR
    carousel_brief_file: Path = CAROUSEL_BRIEF_FILE


class Builder:
    def __init__(self, api: Api | None, run: Callable[..., Result], opts: Options, lock: HfLock | None = None):
        self.api, self.run, self.opts = api, run, opts
        self.lock = lock or HfLock(run)
        if isinstance(run, Runner):
            run.tick = self.beat_stage
        self.build: dict = {}
        self.last_result: dict = {}
        self.stage = "start"

    # ── bookkeeping
    @property
    def root(self) -> Path:
        return self.opts.root

    def state_dir(self, build_id: int | None = None) -> Path:
        return self.opts.state_root / str(build_id or self.build["id"])

    def beat_stage(self, stage: str) -> None:
        self.beat(stage)

    def beat(self, stage: str = "") -> None:
        self.stage = stage or self.stage
        if self.api is None or not self.build:
            return
        if self.api.heartbeat(self.build["id"], self.stage, log_tail()):
            raise Cancelled("cancelled by the owner")

    def exec(self, step: Step, what: str | None = None) -> Result:
        self.beat(step.stage)
        log(f"run {step.describe()}")
        return run_ok(self.run, step.argv, what or step.stage, cwd=step.cwd, env=step.env, stage=step.stage)

    def save_state(self, state: dict) -> None:
        d = self.state_dir()
        d.mkdir(parents=True, exist_ok=True)
        write_json(d / "state.json", state, indent=2)

    def load_state(self) -> dict | None:
        p = self.state_dir() / "state.json"
        return read_json(p) if p.exists() else None

    # ── entry point for one claimed build
    def handle(self, build: dict) -> None:
        self.build, self.stage, self.last_result = build, "start", {}
        log(f"claimed build #{build.get('id')} kind={build.get('kind')} step={build.get('step')} path={build.get('path')}")
        try:
            check_build(build)
            self.dispatch(build)
        except Superseded as e:
            log(f"dropped build #{build.get('id')}: {e}")
        except BaseException as e:  # noqa: BLE001 — the server must hear about every failure, and the lock must go
            self.fail(e)
            if not isinstance(e, Exception):
                raise
        finally:
            self.lock.release()

    def dispatch(self, build: dict) -> None:
        step, path = build["step"], build["path"]
        if step == "rollback":
            self.rollback_step()
        elif path == MATCH_PATH:
            self.ai_storyboard() if step == "storyboard" else self.carousel_render()
        elif path == "direct":
            self.direct_render()
        elif path == "voice":
            self.voice_storyboard() if step == "storyboard" else self.voice_render()
        else:
            self.ai_storyboard() if step == "storyboard" else self.ai_render()

    def fail(self, e: BaseException) -> None:
        message = " ".join((str(e) or type(e).__name__).split())[-ERROR_CHARS:]
        log(f"failed build #{self.build.get('id')}: {message}")
        build_id = self.build.get("id")
        if build_id is None or self.api is None:
            return
        try:
            self.api.heartbeat(build_id, f"failed: {self.stage}", log_tail())
        except (BuilderError, OSError):
            pass
        if self.build.get("path") == "voice" and self.build.get("step") != "rollback":
            try:
                self.rollback()
            except Exception as err:  # noqa: BLE001
                message = f"{message} (rollback also failed: {err})"[-ERROR_CHARS:]
        try:
            self.api.finish(build_id, "failed", "cancelled" if isinstance(e, Cancelled) else message)
        except (BuilderError, OSError) as err:
            log(f"could not report the failure: {err}")

    # ── voice path
    def vo_file(self) -> Path:
        return self.root / "videos" / "_series" / "vo-scripts.json"

    def voice_prepare(self) -> dict:
        """Back up, apply the changes to the entry, build the voice. Returns the state (also saved to disk)."""
        build = self.build
        key = build["script"]["build_key"]
        self.rollback()  # leftovers of an earlier attempt of this build: restore first, so the new backup is of clean files
        data = read_json(self.vo_file())
        entry = (data.get("videos") or {}).get(key)
        if entry is None:
            raise BuilderError(f"{key} is not in vo-scripts.json")
        state = self.backup(build, entry, key)
        apply_changes(entry, build)
        write_json(self.vo_file(), data)
        log(f"applied {len(build.get('changes') or [])} change(s) to vo-scripts.json entry {key}")
        with self.heavy():
            for step in vo_steps(self.root, build):
                self.exec(step)
        state["status"] = "prepared"
        self.save_state(state)
        return state

    @contextmanager
    def heavy(self) -> Iterator[None]:
        """Hold /tmp/wmv-hf.lock for voice generation and renders; always released."""
        self.lock.acquire(self.opts.lock_wait_s)
        try:
            yield
        finally:
            self.lock.release()

    def backup(self, build: dict, entry: dict, key: str) -> dict:
        d = self.state_dir() / "backup"
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True)
        shutil.copy2(self.vo_file(), d / "vo-scripts.json")
        items = []
        for i, src in enumerate(backup_targets(self.root, build, entry)):
            dest = d / "files" / str(i)
            existed = src.exists()
            if existed:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src, dest) if src.is_dir() else shutil.copy2(src, dest)
            items.append({"src": str(src), "backup": str(dest) if existed else None, "dir": src.is_dir()})
        state = {"build_id": build["id"], "key": key, "entry_before": json.loads(json.dumps(entry)), "files": items, "old_final": None, "status": "backed_up"}
        self.save_state(state)
        return state

    def rollback(self) -> None:
        """Restore the vo-scripts entry, the backed-up project files and the old finished video of this build."""
        state = self.load_state()
        if not state or state.get("status") in ("rolled_back", "done"):
            return
        data = read_json(self.vo_file())
        data["videos"][state["key"]] = state["entry_before"]
        write_json(self.vo_file(), data)
        for item in state["files"]:
            src = Path(item["src"])
            if src.is_dir():
                shutil.rmtree(src)
            elif src.exists():
                src.unlink()
            if item["backup"]:
                src.parent.mkdir(parents=True, exist_ok=True)
                b = Path(item["backup"])
                shutil.copytree(b, src) if b.is_dir() else shutil.copy2(b, src)
        old = state.get("old_final")
        if old and old.get("backup"):
            shutil.copy2(old["backup"], old["path"])
        state["status"] = "rolled_back"
        self.save_state(state)
        log(f"rolled back build #{self.build['id']} from its backup")

    def rollback_step(self) -> None:
        if self.build["path"] == "voice":
            self.rollback()
        self.api.finish(self.build["id"], "done")

    def voice_storyboard(self) -> None:
        build = self.build
        state = self.voice_prepare()
        entry = state_entry_after(self.vo_file(), state["key"])
        beats = changed_beats(entry, build)
        if not beats:
            raise BuilderError("no timed beat to snapshot for these changes")
        sheets = self.make_before_after(entry, beats)
        names = []
        for p in sheets:
            self.api.upload(build["id"], p)
            names.append(p.name)
        note = "; ".join(f"{c['target']} {c['field']}" for c in build["changes"])[:300]
        self.api.storyboard(build["id"], "A", f"Before and after, {len(beats)} changed beat(s)", note, names)
        self.api.finish(build["id"], "waiting_approval")
        log(f"build #{build['id']} waits for approval")

    def snapshot(self, proj: Path, times: list[float]) -> dict[float, Path]:
        """hf-serial.sh queues behind other heavy jobs and takes /tmp/wmv-hf.lock itself, so this builder does not hold the lock here."""
        snap_dir = proj / "snapshots"
        started = time.time() - 1
        at = ",".join(f"{t:g}" for t in times)
        self.exec(Step("snapshot", ["scripts/hf-serial.sh", str(proj), "snapshot", "--at", at], self.root))
        files = sorted(p for p in snap_dir.glob("frame-*.png") if p.stat().st_mtime >= started)
        if len(files) < len(times):
            raise BuilderError(f"snapshot wrote {len(files)} frame(s) for {len(times)} time(s)")
        return dict(zip(times, files[-len(times):]))

    def make_before_after(self, entry: dict, beats: list[tuple[str, float]]) -> list[Path]:
        build, work = self.build, self.state_dir() / "sheet"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        old = find_finished(self.root, (build.get("piece") or {}).get("key", "")) if build.get("piece") else None
        base_proj = project_path(self.root, build, entry)
        rows: list[tuple[Path | None, Path]] = []
        for part in dict.fromkeys(p for p, _ in beats):
            times = sorted({t for p, t in beats if p == part})
            proj = base_proj if part == "base" else base_proj / "hooks" / part[len("hook-"):]
            shots = self.snapshot(proj, times)
            for t in times:
                rows.append((self.before_frame(old, part, t, work), shots[t]))
        paths = []
        for i in range(min(MAX_SHEETS, -(-len(rows) // SHEET_ROWS))):
            out = work / f"storyboard-{i + 1}.jpg"
            run_ok(self.run, sheet_command(rows[i * SHEET_ROWS:(i + 1) * SHEET_ROWS], out), "contact sheet", stage="sheet")
            paths.append(out)
        return paths

    def before_frame(self, old: Path | None, part: str, t: float, work: Path) -> Path | None:
        """A frame of the existing finished video at the same time. Only reliable for base beats in a full cut and for hook beats."""
        piece_hook = (self.build.get("piece") or {}).get("cut") == "hook"
        if old is None or (part == "base" and piece_hook):
            return None  # a hook cut shifts base times by the hook's length: unknown here, so the tile is black
        out = work / f"before-{part}-{t:g}.jpg"
        run_ok(self.run, ["ffmpeg", "-v", "error", "-ss", f"{t:g}", "-i", str(old), "-frames:v", "1", "-y", str(out)], "before frame", stage="sheet")
        return out

    def voice_render(self) -> None:
        build, bid = self.build, self.build["id"]
        state = self.load_state()
        if state is None or state.get("status") != "prepared":
            log("no usable state from the storyboard step: preparing again")
            state = self.voice_prepare()
        data = read_json(self.vo_file())
        entry = data["videos"][state["key"]]
        out_dir = self.state_dir() / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        plan = plan_voice_render(self.root, build, entry, out_dir)
        old = find_finished(self.root, build["piece"]["key"]) if build.get("piece") else None
        before_s = self.duration_of(old) if old else None
        if plan.produced == old and old is not None:  # the cut scripts overwrite the old finished file: keep a copy
            keep = self.state_dir() / "old-final.mp4"
            shutil.copy2(old, keep)
            state["old_final"] = {"path": str(old), "backup": str(keep)}
            self.save_state(state)
        for p in plan.removals:
            p.unlink(missing_ok=True)
        with self.heavy():
            for step in plan.steps:
                self.exec(step)
        final = out_dir / final_name(build)
        if plan.produced != final:
            if not plan.produced.exists():
                raise BuilderError(f"the render produced no file at {plan.produced.name}")
            shutil.move(str(plan.produced), str(final))
        if state.get("old_final"):
            shutil.copy2(state["old_final"]["backup"], state["old_final"]["path"])
        self.deliver(final, before_s)
        for p in out_dir.glob("*.raw.mp4"):
            p.unlink(missing_ok=True)
        state["status"] = "done"
        self.save_state(state)

    def duration_of(self, path: Path) -> float | None:
        res = self.run(probe_steps(path), stage="probe")
        try:
            return float(json.loads(res.stdout)["format"]["duration"])
        except (ValueError, KeyError, TypeError):
            return None

    def direct_render(self) -> None:
        """Render the project as it stands (the owner edited it in the editor): check, render, master, deliver. No AI."""
        build = self.build
        folder = (build.get("piece") or {}).get("project_dir") or (build.get("script") or {}).get("project_dir")
        if not folder:
            raise BuilderError("this piece has no project folder recorded")
        proj = (self.root / folder).resolve()
        if self.root.resolve() not in proj.parents or not (proj / "index.html").is_file():
            raise BuilderError(f"no HyperFrames project at {folder}")
        out_dir = self.state_dir() / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        stem, bid = output_stem(build), build["id"]
        raw, final = out_dir / f"{stem}_r{bid}.raw.mp4", out_dir / final_name(build)
        old = find_finished(self.root, build["piece"]["key"]) if build.get("piece") else None
        before_s = self.duration_of(old) if old else None
        self.exec(Step("check", [str(self.root / "scripts" / "hf-serial.sh"), folder, "check"], self.root))
        with self.heavy():
            self.exec(Step("render", ["caffeinate", "-i", "npx", "--yes", f"{HF_PIN}", "render", ".", "--output", str(raw),
                                      "--workers", "2", "--variables", json.dumps({"city": build_city(build)})],
                           proj, {"HF_CAPTURE_PARALLEL_STREAM": "true"}))
            self.exec(Step("master", ["npm", "run", "master", "--", str(raw), str(final)], self.root))
        self.deliver(final, None if before_s is None else before_s, project_dir=folder, loose=True)
        raw.unlink(missing_ok=True)

    def deliver(self, final: Path, before_s: float | None, project_dir: str | None = None, loose: bool = False) -> None:
        """ffprobe sanity, upload, register the piece, finish done, delete the local file. `loose`: a hand edit may
        change the length, so the old duration is not a limit."""
        self.beat("probe")
        res = run_ok(self.run, probe_steps(final), "ffprobe", stage="probe")
        duration = check_probe(json.loads(res.stdout), None if loose else before_s)
        self.beat("upload")
        self.api.upload(self.build["id"], final)
        self.api.video(self.build["id"], final.name, build_city(self.build), duration, project_dir)
        self.api.finish(self.build["id"], "done")
        final.unlink(missing_ok=True)
        log(f"build #{self.build['id']} done: {final.name} ({duration:.1f}s)")

    # ── ai path
    def ai_paths(self) -> tuple[Path, Path, Path]:
        d = self.state_dir()
        stem = output_stem(self.build)
        return d / "sheet", d / "out" / f"{stem}_r{self.build['id']}.raw.mp4", d / "out" / final_name(self.build)

    # ── carousel made from a picture-led reference (path match)
    def carousel_paths(self) -> dict[str, Path]:
        """Where a carousel build works. Pictures and the spec live in the kit (so later renders find them); the
        reference copy, the storyboard sheets and the rendered slides live in the build's own state folder."""
        build, root, state = self.build, self.root, self.state_dir()
        sid, city = build["script"]["studio_id"], build_city(build)
        return {"project": root / "carousels" / "match" / sid, "spec": root / "carousels" / "specs" / f"{sid}.{city}.json",
                "reference": state / "reference", "sheet": state / "sheet", "out": state / "out",
                "slides": state / "out" / sid / city / build["carousel"]["design"]}

    def carousel_brief(self) -> str:
        build, root, paths = self.build, self.root, self.carousel_paths()
        car, ref, images = build["carousel"], build.get("reference") or {}, build.get("images") or {}
        look = ref.get("look")
        values = {"PROJECT_ROOT": root, "BUILD_ID": build["id"], "STEP": build["step"], "IDEA": json.dumps(build.get("idea") or {}),
                  "STUDIO_ID": build["script"]["studio_id"], "CITY": car["city"], "DESIGN": car["design"],
                  "SHORTCODE": ref.get("shortcode"), "REFERENCE_URL": ref.get("url") or "", "REFERENCE_DIR": paths["reference"],
                  "LOOK_SHEET": json.dumps(look, indent=1, ensure_ascii=False) if look else "(none was written: look harder yourself)",
                  "PROJECT_DIR": paths["project"], "PROJECT_REL_FULL": paths["project"].relative_to(root),
                  "PROJECT_REL": paths["project"].relative_to(root / "carousels"),
                  "SPEC_FILE": paths["spec"], "SHEET_DIR": paths["sheet"], "OUT_DIR": paths["out"], "SLIDES_DIR": paths["slides"],
                  "IMAGE_CAP": images.get("cap", 24), "IMAGE_PROVIDER": images.get("provider", "higgsfield"),
                  "ROUND": car.get("round") or 1,
                  "REJECTIONS": "\n".join(f"- {note}" for note in car.get("rejections") or []) or "(none)",
                  "STORYBOARD": json.dumps(build.get("storyboard") or {}, ensure_ascii=False)}
        text = self.opts.carousel_brief_file.read_text(encoding="utf-8")
        for k, v in values.items():
            text = text.replace("{{" + k + "}}", str(v))
        return text

    def carousel_argv(self) -> list[str]:
        paths, state = self.carousel_paths(), self.state_dir()
        allow = ["Read", "Glob", "Grep", "Skill", f"Edit(/{paths['project']}/**)", f"Write(/{paths['project']}/**)",
                 f"Edit(/{paths['spec']})", f"Write(/{paths['spec']})", f"Edit(/{state}/**)", f"Write(/{state}/**)",
                 "Bash(python3 scripts/gen-image.py:*)", "Bash(python3 scripts/ref-compare.py:*)", "Bash(scripts/ref-look.sh:*)",
                 "Bash(python3 carousels/render.py:*)", "Bash(node carousels/lint.mjs:*)", "Bash(ffmpeg:*)", "Bash(ffprobe:*)",
                 "Bash(caffeinate:*)", "Bash(mkdir:*)", "Bash(ls:*)", "Bash(cp:*)"]
        return [self.opts.claude_bin, "-p", "--model", self.opts.claude_model, "--output-format", "json", "--no-session-persistence",
                "--strict-mcp-config", "--permission-mode", "acceptEdits", "--add-dir", str(paths["project"]), "--add-dir", str(state),
                "--allowedTools", *allow]

    def prepare_carousel(self) -> None:
        """Before Claude starts: the spec as the site holds it (first time only, so its own edits survive the approval
        wait), the reference's slides copied where it can open them, and the work folders."""
        build, paths = self.build, self.carousel_paths()
        for key in ("project", "sheet", "out"):
            paths[key].mkdir(parents=True, exist_ok=True)
        (paths["project"] / "img").mkdir(exist_ok=True)
        marker = self.state_dir() / "spec-written"
        if not (marker.is_file() and paths["spec"].is_file()):
            paths["spec"].parent.mkdir(parents=True, exist_ok=True)
            write_json(paths["spec"], build["script"]["spec"], indent=1)
            self.state_dir().mkdir(parents=True, exist_ok=True)
            marker.write_text(str(build["script"].get("version") or ""), encoding="utf-8")
        if not (paths["reference"] / "ref-sheet.jpg").is_file():
            self.exec(Step("reference-look", ["scripts/ref-look.sh", build["reference"]["shortcode"], str(paths["reference"])],
                           self.root), "reference slides (send the post to Kronus once so it is downloaded)")

    def image_env(self) -> dict[str, str]:
        images = self.build.get("images") or {}
        return {"WMV_IMAGE_PROVIDER": str(images.get("provider", "higgsfield")), "WMV_IMAGE_CAP": str(images.get("cap", 24))}

    def credits_left(self) -> float | None:
        """The image service's balance after this build, for the low-credit note on the Ideas page. None if unknown."""
        paths = self.carousel_paths()
        res = self.run(["python3", "scripts/gen-image.py", "--project", str(paths["project"]), "--status"], cwd=self.root,
                       timeout=120, stage="credits")
        found = BALANCE_RE.search(scrub(res.stdout))
        return float(found.group(1)) if found and not res.returncode else None

    def carousel_render(self) -> None:
        """After the owner approved the first two slides: Claude makes the rest and renders every slide; then the spec
        and the slides go to the site the same way a rendered carousel always does, and the build is done."""
        build, paths = self.build, self.carousel_paths()
        self.run_claude()
        sid, city, design = build["script"]["studio_id"], build_city(build), build["carousel"]["design"]
        if not (paths["slides"] / "01.jpg").is_file():
            raise BuilderError(f"Claude rendered no slides in {paths['slides'].name}")
        spec = read_json(paths["spec"])
        self.beat("upload")
        worker = carousel_worker()
        studio = self.api.studio()
        try:
            studio.put_spec(sid, city, spec)
            worker.upload_folder(studio, sid, city, design, paths["out"] / sid / city, spec)
        except worker.WorkerError as e:
            raise BuilderError(str(e)) from None
        self.api.carousel(build["id"], sid, city, design, self.credits_left())
        self.api.finish(build["id"], "done")
        shutil.rmtree(paths["out"], ignore_errors=True)
        log(f"build #{build['id']} done: carousel {sid} {city} {design}")

    def brief(self) -> str:
        if self.build.get("kind") == "carousel":
            return self.carousel_brief()
        build, root = self.build, self.root
        sheet, raw, final = self.ai_paths()
        pdir = (build.get("script") or {}).get("project_dir") or "videos"
        piece = build.get("piece") or {}
        old = find_finished(root, piece["key"]) if piece else None
        task = storyboard_task(build, old)
        values = {"PROJECT_ROOT": root, "BUILD_ID": build["id"], "KIND": build.get("kind"), "STEP": build["step"],
                  "IDEA": json.dumps(build.get("idea") or {}), "PROJECT_DIR": pdir, "PROJECT_ABS": root / pdir,
                  "CITY": build_city(build), "BUILD_JSON": json.dumps(build, indent=1, ensure_ascii=False),
                  "STORYBOARD_TASK": task, "SHEET_DIR": sheet, "RAW_OUT": raw, "FINAL_OUT": final,
                  "REFERENCE": reference_section(build, self.reference_paths()) if build.get("reference") else ""}
        text = self.opts.brief_file.read_text(encoding="utf-8")
        for k, v in values.items():
            text = text.replace("{{" + k + "}}", str(v))
        return text

    def claude_argv(self) -> list[str]:
        if self.build.get("kind") == "carousel":
            return self.carousel_argv()
        pdir = self.root / ((self.build.get("script") or {}).get("project_dir") or "videos")
        state = self.state_dir()
        allow = ["Read", "Glob", "Grep", "Skill", f"Edit(/{pdir}/**)", f"Write(/{pdir}/**)", f"Edit(/{state}/**)", f"Write(/{state}/**)",
                 "Bash(node:*)", "Bash(npm run:*)", f"Bash(npx --yes {HF_PIN}:*)", "Bash(scripts/hf-serial.sh:*)", "Bash(scripts/build-hook-cuts.sh:*)",
                 "Bash(ffmpeg:*)", "Bash(ffprobe:*)", "Bash(caffeinate:*)", "Bash(mkdir:*)", "Bash(ls:*)", "Bash(cp:*)"]
        if self.build.get("reference"):  # a matched reel may need generated stills in the reference's picture style
            allow += ["Bash(python3 scripts/gen-image.py:*)", "Bash(python3 scripts/ref-compare.py:*)"]
        return [self.opts.claude_bin, "-p", "--model", self.opts.claude_model, "--output-format", "json", "--no-session-persistence",
                "--strict-mcp-config", "--permission-mode", "acceptEdits", "--add-dir", str(pdir), "--add-dir", str(state),
                "--allowedTools", *allow]

    # ── "Match the reference reel": the source video and its frames go into the build's state folder
    def reference_paths(self) -> dict[str, Path]:
        d = self.state_dir() / "reference"
        return {"video": d / "reference.mp4", "frames": d / "frames", "sheet": d / "reference-sheet.jpg"}

    def prepare_reference(self) -> None:
        ref = self.build.get("reference") or {}
        shortcode = str(ref.get("shortcode") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{5,40}", shortcode):
            raise BuilderError("The build has no usable reference reel")
        src = self.opts.reference_dir / f"{shortcode}.mp4"
        if not src.is_file():
            raise BuilderError(f"Reference video {shortcode} is not on this Mac; send the reel to Kronus once so it is downloaded")
        paths = self.reference_paths()
        if paths["sheet"].is_file() and paths["video"].is_file():
            return  # the storyboard step already made them; the render step reuses them
        paths["frames"].mkdir(parents=True, exist_ok=True)
        for step in reference_steps(src, paths):
            self.exec(step, "reference frames")

    def run_claude(self) -> dict:
        carousel = self.build.get("kind") == "carousel"
        if carousel:
            self.prepare_carousel()
        else:
            sheet, raw, final = self.ai_paths()
            for p in (sheet, raw.parent):
                p.mkdir(parents=True, exist_ok=True)
            if self.build.get("reference"):
                self.prepare_reference()
        self.beat("claude")
        log(f"run headless claude ({self.opts.claude_model}) for build #{self.build['id']}")
        env = self.image_env() if carousel or self.build.get("reference") else None
        res = self.run(self.claude_argv(), cwd=self.root, env=env, timeout=AI_TIMEOUT_SECONDS, stage="claude",
                       input_text=self.brief())
        self.last_result = parse_result(res)
        return self.last_result

    def ai_storyboard(self) -> None:
        build = self.build
        result = self.run_claude()
        sheet = self.carousel_paths()["sheet"] if build.get("kind") == "carousel" else self.ai_paths()[0]
        options = result.get("options") or [{k: result.get(k) for k in ("option", "title", "note", "files")}]
        if not options or not all(o.get("files") for o in options):
            raise BuilderError("Claude reported no storyboard files")
        for o in options:
            for name in o["files"]:
                p = sheet / Path(str(name)).name
                if not p.is_file():
                    raise BuilderError(f"storyboard file {p.name} was not written")
                self.api.upload(build["id"], p)
            self.api.storyboard(build["id"], str(o.get("option") or "A"), str(o.get("title") or "Storyboard"),
                                str(o.get("note") or ""), [Path(str(n)).name for n in o["files"]])
        self.api.finish(build["id"], "waiting_approval")

    def ai_render(self) -> None:
        build = self.build
        self.run_claude()
        _, raw, final = self.ai_paths()
        if not final.is_file():
            raise BuilderError(f"Claude did not write {final.name}")
        old = find_finished(self.root, build["piece"]["key"]) if build.get("piece") else None
        self.deliver(final, self.duration_of(old) if old else None, project_dir=self.reported_project())
        raw.unlink(missing_ok=True)

    def reported_project(self) -> str | None:
        """The project folder Claude built in (BUILDER_RESULT.project_dir, relative to wmv-hyperframes), when it is real."""
        folder = str((self.last_result or {}).get("project_dir") or (self.build.get("script") or {}).get("project_dir") or "").strip("/")
        if not folder or folder.startswith("/") or ".." in Path(folder).parts or not folder.startswith("videos/"):
            return None
        return folder if (self.root / folder / "index.html").is_file() else None


def state_entry_after(vo_file: Path, key: str) -> dict:
    return read_json(vo_file)["videos"][key]


def reference_steps(src: Path, paths: dict[str, Path]) -> list[Step]:
    """Copy the reference reel into the state folder, write 10 fps frames, and a 2 fps contact sheet (8 across)."""
    cwd = paths["video"].parent
    return [Step("reference-copy", ["cp", str(src), str(paths["video"])], cwd),
            Step("reference-frames", ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vf", "fps=10,scale=540:-2",
                                      str(paths["frames"] / "%03d.jpg")], cwd),
            Step("reference-sheet", ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vf", "fps=2,scale=270:-2,tile=8x8",
                                     "-frames:v", "1", "-q:v", "3", str(paths["sheet"])], cwd)]


def reference_section(build: dict, paths: dict[str, Path]) -> str:
    """The brief's "Match the reference reel" section (empty for every other build)."""
    ref = build.get("reference") or {}
    return f"""## This build matches a reference reel
The owner picked "Match the reference reel": the new video must look and move like the reel this idea came from
({ref.get('url') or ref.get('shortcode')}, {ref.get('duration_s') or '?'} s). Copying its look is the whole job.
- The reel: `{paths['video']}`. Frames at 10 fps: `{paths['frames']}/NNN.jpg` (frame N is at (N-1)/10 s). Contact sheet (2 fps): `{paths['sheet']}`.
- First LOOK at the contact sheet and enough single frames, then measure with ffmpeg/ffprobe (frame differences give exact
  timings): layout and sizes of every element, colours, type, what changes and when (to the frame), the motion path,
  how elements enter (cut or tween), the length, and whether it has voice, captions or only music. Write it down as
  `motion-spec.md` in the project folder before building anything.
- The reference wins on layout, motion, pacing, length and audio type. This overrides the house beat structure
  (HOOK/SPIRAL/TURN), "captions always on", the house fonts and the 30 s length in CLAUDE.md. Add VO or captions only if the reel has them.
- WMV swaps in only: the words (from the idea's storyline and hooks; the script's spoken lines are a source of words,
  not a structure), real Dubai/Bangalore event images from `media/` and `data/<city>/footage-events.json` in place of
  the reel's own pictures, and the house end card after the reel's length (payoff, "Tonight is allowed.", wheresmyvibe.com).
  Copy rules, no yellow, and numbers only from data still apply.
- Check yourself against the reel: the storyboard and the final review are reference frame | new frame at the same timestamps.
- When the reel's look depends on pictures WMV does not have (a borrowed art style such as game scenes, illustrated or
  generated stills), make them, never skip them: `python3 scripts/gen-image.py --project <project folder> --key <name>
  --aspect 9:16 --prompt "<subject, setting, the reel's picture style named concretely>" --image <a crop of the reference frame>`.
  The pictures land in `<project folder>/img/`. At most {(build.get('images') or {}).get('cap', 24)} pictures for the piece; for the storyboard make only
  the ones its sheets need. Realistic scenes, people small and dressed neutrally, no close-up bodies, no logos, never
  another brand's name. Words stay in HTML over the picture. Say how many pictures you made in the storyboard note.
"""


def storyboard_task(build: dict, old: Path | None) -> str:
    if build.get("reference"):
        return ("Build the recreation itself (see \"This build matches a reference reel\"): measure, write `motion-spec.md`, build the "
                "HyperFrames composition in the project folder, then `scripts/hf-serial.sh <dir> snapshot --at <times>` at 6 to 8 moments "
                "spread over the reel. Make ONE side-by-side sheet per 4 moments, each row = the reference frame at that time "
                "(from the frames folder) | your snapshot at the same time, 360x640 each, with ffmpeg hstack/vstack. Write them to the sheet "
                "folder as `option-A-1.jpg`, `option-A-2.jpg` and report ONE option `A` titled \"Faithful recreation\", with a note "
                "listing what you swapped and anything you could not match.")
    if build.get("kind") == "reel_rebuild":
        return (f"Make the edits listed in `changes` in `{(build.get('script') or {}).get('project_dir')}` (on-screen text, visuals, spoken lines; "
                "spoken lines through `node scripts/build-vo.mjs <key>`). Snapshot every changed beat after the edit "
                "(`scripts/hf-serial.sh <dir> snapshot --at ...`) and build ONE before/after contact sheet per 4 beats: left = the existing finished video "
                f"at that time (`ffmpeg -ss <t> -i {old or '<the old piece>'} -frames:v 1`), right = the new snapshot. "
                "Write the sheets to the sheet folder as `option-A-1.jpg`, `option-A-2.jpg`, ... and report one option `A`.")
    return ("Write THREE storyboard options A, B and C for the approved script (one still per beat as an HTML board, then a JPG contact sheet), "
            "the same method as `storyboards/I-108-ten-second-friday/` (A.html -> A.jpg, A-1.jpg ...). Keep the boards and sheets in the sheet folder "
            "and name the deliverables `option-A-1.jpg`, `option-B-1.jpg`, `option-C-1.jpg` (add -2, -3 for more sheets). "
            "Render HTML to JPG with the Playwright headless shell, never with the Google Chrome app. Report options A, B and C with a title and a one or two sentence note each.")


def parse_result(res: Result) -> dict:
    """The BUILDER_RESULT line of headless Claude's final answer (`--output-format json` wraps it in {"result": "..."})."""
    text = res.stdout
    try:
        text = str(json.loads(res.stdout).get("result") or res.stdout)
    except (ValueError, AttributeError):
        pass
    found = RESULT_RE.findall(text)
    if res.returncode:
        raise BuilderError(f"claude exited {res.returncode}: {' '.join(text.split())[-200:]}")
    if not found:
        raise BuilderError("Claude gave no BUILDER_RESULT line")
    result = json.loads(found[-1])
    if not result.get("ok"):
        raise BuilderError(str(result.get("error") or "Claude reported failure")[:ERROR_CHARS])
    return result


# ── Dry run ──

def plan_lines(build: dict, opts: Options, vo_data: dict | None = None) -> list[str]:
    """What this build would do, as text. Touches nothing."""
    if build.get("kind") == "carousel" and build.get("path") != MATCH_PATH:
        return [f"build #{build.get('id')} carousel: {CAROUSEL_MSG}"]
    check_build(build)
    root = opts.root
    out = [f"build #{build['id']} {build.get('kind')} step={build['step']} path={build['path']} city={build_city(build)}"]
    if build.get("kind") == "carousel":
        b = Builder(None, Runner(), opts)
        b.build = build
        paths = b.carousel_paths()
        out += [f"write the spec to {paths['spec']} (first time only)", f"scripts/ref-look.sh {build['reference']['shortcode']} {paths['reference']}",
                " ".join(b.carousel_argv()[:6]) + " ... (brief on stdin, 45 min limit)", f"brief: {opts.carousel_brief_file}"]
        out += [f"upload sheet(s) from {paths['sheet']}, storyboard, finish waiting_approval" if build["step"] == "storyboard"
                else f"expect {paths['slides']}/01.jpg, put the spec, upload the slides, register the carousel, finish done"]
        return out
    if build["step"] == "rollback":
        return out + ["restore the backup of this build (vo-scripts entry, project files, old finished video)" if build["path"] == "voice"
                      else "nothing to restore on the ai path", "finish done"]
    if build["path"] == "ai":
        b = Builder(None, Runner(), opts)
        b.build = build
        if build.get("reference"):
            src = opts.reference_dir / f"{build['reference'].get('shortcode')}.mp4"
            out += [f"reference reel {src}" + ("" if src.is_file() else " (MISSING: the build would fail)")]
            out += [s.describe() for s in reference_steps(src, b.reference_paths())]
        out += [" ".join(b.claude_argv()[:6]) + " ... (brief on stdin, 45 min limit)", f"brief: {opts.brief_file}"]
        out += [f"upload sheet(s) from {b.ai_paths()[0]}, storyboard, finish waiting_approval" if build["step"] == "storyboard"
                else f"expect {b.ai_paths()[2]}, ffprobe, upload, video, finish done"]
        return out
    key = build["script"]["build_key"]
    data = vo_data if vo_data is not None else read_json(root / "videos" / "_series" / "vo-scripts.json")
    entry = json.loads(json.dumps((data.get("videos") or {})[key]))
    out.append(f"back up vo-scripts.json entry {key} and {len(backup_targets(root, build, entry))} project path(s) to {opts.state_root / str(build['id']) / 'backup'}")
    apply_changes(entry, build)
    out += [f"change: {c['target']} {c['field']} -> {c.get('after')!r}" for c in build.get("changes") or []]
    out += [s.describe() for s in vo_steps(root, build)]
    if build["step"] == "storyboard":
        out += [f"snapshot {part} at {t}s" for part, t in changed_beats(entry, build)]
        out += ["before frames from the existing finished video, ffmpeg contact sheet(s), upload, storyboard, finish waiting_approval"]
    else:
        plan = plan_voice_render(root, build, entry, opts.state_root / str(build["id"]) / "out")
        out += [f"remove stale {p}" for p in plan.removals] + [s.describe() for s in plan.steps]
        out += ["ffprobe (1080x1920, 30 fps, audio, duration within 15%)", f"upload {final_name(build)}, video, finish done, delete the raw file"]
    return out


# ── Modes ──

def cycle(api: Api, builder: Builder, opts: Options, free: Callable[[], int] = disk_free) -> str:
    """One poll: guards, then claim and handle at most one build. Returns what happened (for logs and tests)."""
    if free() < MIN_FREE_BYTES:
        log(f"skipping: only {free() / 1e9:.2f} GB free on /, need 1 GB")
        return "low-disk"
    if builder.lock.busy():
        log("skipping: another heavy job holds /tmp/wmv-hf.lock")
        return "busy"
    limits = api.limits()
    if limits and limits.get("builds_today", 0) >= limits.get("cap", 10 ** 9):
        log(f"skipping: daily cap reached ({limits.get('builds_today')}/{limits.get('cap')})")
        return "cap"
    build = api.claim(opts.worker)
    if build is None:
        return "idle"
    builder.handle(build)
    return "handled"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build videos for the site's Rebuild and new-reel requests on this Mac.")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="claim one build, do its step, exit (default)")
    mode.add_argument("--loop", action="store_true", help="repeat every --interval seconds")
    ap.add_argument("--interval", type=int, default=180)
    ap.add_argument("--dry-run", action="store_true", help="print the plan for --build-file; claims and touches nothing")
    ap.add_argument("--build-file", type=Path, help="a build as JSON (the claim answer's `build`)")
    ap.add_argument("--project", default=DEFAULT_PROJECT, help="the wmv-hyperframes folder")
    args = ap.parse_args(argv)
    opts = Options(root=Path(args.project).expanduser())
    if args.dry_run:
        if not args.build_file:
            ap.error("--dry-run needs --build-file")
        raw = read_json(args.build_file)
        for line in plan_lines(raw.get("build", raw), opts):
            print(line)
        return 0
    instance = single_instance()
    if instance is None:
        log("another builder is already running")
        return 0
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    api = Api(*load_settings())
    builder = Builder(api, Runner(), opts)
    atexit.register(builder.lock.release)
    while True:
        try:
            cycle(api, builder, opts)
        except (BuilderError, urllib.error.URLError, TimeoutError, OSError) as e:
            log(f"server unreachable or refused: {e}")
            if not args.loop:
                return 1
        if not args.loop:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
