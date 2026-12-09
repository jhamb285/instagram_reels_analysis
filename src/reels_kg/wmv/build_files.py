"""Files the Mac builder attaches to a build: storyboard sheets (jpg/png) and the finished mp4.

Same three calls as the carousel worker's chunked upload, with the file name in the path: start (size + sha256), put each
chunk (any order, a chunk can be sent again), finish (size and sha256 are checked). Files wait in
`<library dir>/_builds/<build id>/`; a finished mp4 is moved into the library folder itself when the video is registered,
because the library serves and posts videos from there. Sessions live in `<library dir>/_builds/_sessions/`.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path

from . import builds, config

CHUNK_SIZE = 512 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_MP4_BYTES = 150 * 1024 * 1024
SESSION_MAX_AGE = 60 * 60
MAX_SESSIONS = 6
_COPY = 1024 * 1024
_lock = threading.Lock()


def root() -> Path:
    return Path(config.WMV_LIBRARY_DIR) / "_builds"


def build_dir(build_id: int) -> Path:
    return root() / str(int(build_id))


def _sessions() -> Path:
    return root() / "_sessions"


def _session(upload_id: str) -> Path:
    if not upload_id.isalnum() or len(upload_id) != 32:
        raise builds.BuildError("Unknown upload", 404)
    return _sessions() / upload_id


def _read(upload_id: str) -> dict:
    try:
        return json.loads((_session(upload_id) / "info.json").read_text())
    except (OSError, ValueError) as e:
        raise builds.BuildError("Unknown or expired upload", 404) from e


def _write(upload_id: str, info: dict) -> None:
    (_session(upload_id) / "info.json").write_text(json.dumps(info))


def _limit(name: str) -> int:
    return MAX_MP4_BYTES if name.lower().endswith(".mp4") else MAX_IMAGE_BYTES


def _check_name(name: str) -> None:
    if not builds.UPLOAD_NAME_RE.match(name) or ".." in name or name.startswith("."):
        raise builds.BuildError("File names use letters, digits . _ - and end in .jpg, .png or .mp4")


def staged(build_id: int, name: str) -> Path | None:
    """The uploaded file `name` of this build, or None."""
    if not builds.UPLOAD_NAME_RE.match(name):
        return None
    path = build_dir(build_id) / name
    return path if path.is_file() else None


def purge_stale_sessions() -> None:
    folder = _sessions()
    if not folder.is_dir():
        return
    cutoff = time.time() - SESSION_MAX_AGE
    for path in folder.iterdir():
        if path.stat().st_mtime < cutoff:
            shutil.rmtree(path, ignore_errors=True)


def start(build_id: int, name: str, size: object, sha256: object) -> dict:
    _check_name(name)
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise builds.BuildError("size must be a whole number of bytes")
    if size > _limit(name):
        raise builds.BuildError(f"{name} is over {_limit(name) // (1024 * 1024)} MB", 413)
    if not isinstance(sha256, str) or len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
        raise builds.BuildError("sha256 must be 64 lowercase hex characters")
    with _lock:
        _sessions().mkdir(parents=True, exist_ok=True)
        purge_stale_sessions()
        if sum(1 for _ in _sessions().iterdir()) >= MAX_SESSIONS:
            raise builds.BuildError("Too many uploads in progress", 429)
        upload_id = uuid.uuid4().hex
        (_session(upload_id)).mkdir()
        (_session(upload_id) / "data.bin").touch()
        _write(upload_id, {"build": build_id, "name": name, "size": size, "sha256": sha256, "chunks": {}})
    return {"upload_id": upload_id, "chunk_size": CHUNK_SIZE}


def put_chunk(build_id: int, name: str, upload_id: str, index: int, body: bytes) -> dict:
    if len(body) > CHUNK_SIZE:
        raise builds.BuildError(f"A chunk is at most {CHUNK_SIZE} bytes", 413)
    if not body:
        raise builds.BuildError("Empty chunk")
    with _lock:
        info = _read(upload_id)
        if info["build"] != build_id or info["name"] != name:
            raise builds.BuildError("This upload belongs to another file", 404)
        offset = index * CHUNK_SIZE
        if index < 0 or offset + len(body) > info["size"]:
            raise builds.BuildError("That chunk is outside the size announced at start", 413)
        with (_session(upload_id) / "data.bin").open("r+b") as f:
            f.seek(offset)
            f.write(body)
        info["chunks"][str(index)] = len(body)
        _write(upload_id, info)
    return {}


def _complete(info: dict) -> bool:
    count = -(-info["size"] // CHUNK_SIZE)
    for i in range(count):
        want = min(CHUNK_SIZE, info["size"] - i * CHUNK_SIZE)
        if info["chunks"].get(str(i)) != want:
            return False
    return True


def finish(build_id: int, name: str, upload_id: str) -> dict:
    """Check size and sha256, then install the file for the build (replacing one of the same name)."""
    info = _read(upload_id)
    if info["build"] != build_id or info["name"] != name:
        raise builds.BuildError("This upload belongs to another file", 404)
    data = _session(upload_id) / "data.bin"
    if not _complete(info) or data.stat().st_size != info["size"]:
        raise builds.BuildError("Some chunks are missing", 409)
    digest = hashlib.sha256()
    with data.open("rb") as f:
        while chunk := f.read(_COPY):
            digest.update(chunk)
    if digest.hexdigest() != info["sha256"]:
        shutil.rmtree(_session(upload_id), ignore_errors=True)
        raise builds.BuildError("checksum mismatch")
    target = build_dir(build_id) / name
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(data, target)
    shutil.rmtree(_session(upload_id), ignore_errors=True)
    return {"name": name, "bytes": info["size"]}


def install_video(build_id: int, name: str) -> Path:
    """Move an uploaded mp4 into the library folder (atomically), where videos are served and posted from."""
    source = staged(build_id, name)
    if source is None:
        raise builds.BuildError(f"{name} was not uploaded for this build")
    target = Path(config.WMV_LIBRARY_DIR) / name
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".mp4.part")
    shutil.copyfile(source, partial)
    os.replace(partial, target)
    source.unlink(missing_ok=True)
    return target


def image_path(build_id: int, name: str) -> Path | None:
    """A storyboard image for the page (never an mp4)."""
    return staged(build_id, name) if name.lower().endswith((".jpg", ".png")) else None
