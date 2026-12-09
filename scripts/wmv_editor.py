#!/usr/bin/env python3
"""WMV editor launcher (runs on Arpit's Mac): the "Open in editor" button of the Ideas page ends up here.

  python3 scripts/wmv_editor.py            serve on http://127.0.0.1:3010 (launchd: com.wmv.editor)
  python3 scripts/wmv_editor.py --check N  print what opening piece N would do; changes nothing

The site only knows a piece's project folder (videos/... inside wmv-hyperframes). This service, on the Mac where the
projects live, does the local part:

  GET /open?piece=N     copy the project aside (once per edit), start HyperFrames Studio on it, redirect to Studio
  GET /render?piece=N   ask the site to render the project as it stands into a new piece (no AI), close the edit
  GET /discard?piece=N  put the copy taken at /open back, close the edit
  GET /health           {"ok": true}

It listens on 127.0.0.1 only, and /open, /render and /discard must come from the WMV site (Referer check), so another
web page cannot trigger them. Reads WMV_CONTENT_URL and WMV_API_TOKEN from the environment or ~/.kronus/wmv-content.env;
the token is only ever sent as a Bearer header and never printed.
"""
from __future__ import annotations

import argparse
import fnmatch
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST, PORT = "127.0.0.1", 3010
ENV_FILE = Path.home() / ".kronus" / "wmv-content.env"
ROOT = Path(os.environ.get("WMV_HYPERFRAMES_ROOT", Path.home() / "Desktop/WMV-AJ/AI_Video/wmv-hyperframes")).expanduser()
EDITS = Path(os.environ.get("WMV_EDITOR_STATE", Path.home() / ".kronus/wmv-builder/edits")).expanduser()
PROJECT_RE = re.compile(r"^videos/[A-Za-z0-9_][A-Za-z0-9_./-]*$")
STUDIO_URL_RE = re.compile(r"Studio:\s+(http://localhost:\d+/\S*)")
SKIP_NAMES = ("node_modules", "renders", "out", ".hyperframes", "*.mp4", "*.mov", ".DS_Store")  # never copied or restored
SKIP = shutil.ignore_patterns(*SKIP_NAMES)
KEEP_BACKUPS = 5


class EditorError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def load_env() -> tuple[str, str]:
    """(site base URL ending in /, token). Values in the environment win over the env file."""
    values: dict[str, str] = {}
    if ENV_FILE.is_file():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#"):
                values[key.removeprefix("export ").strip()] = value.strip().strip("'\"")
    base = os.environ.get("WMV_CONTENT_URL") or values.get("WMV_CONTENT_URL") or ""
    token = os.environ.get("WMV_API_TOKEN") or values.get("WMV_API_TOKEN") or ""
    if not base or not token:
        raise EditorError("WMV_CONTENT_URL / WMV_API_TOKEN are not set (see ~/.kronus/wmv-content.env)", 500)
    return base.rstrip("/") + "/", token


def site(method: str, path: str) -> dict:
    return site_json(method, path, None)


def site_json(method: str, path: str, body: dict | None) -> dict:
    base, token = load_env()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    data = b"" if method != "GET" else None
    if body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    request = urllib.request.Request(f"{base}api/{path}", method=method, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 (the configured site URL)
            return json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8")).get("detail")
        except (ValueError, AttributeError):
            detail = None
        raise EditorError(str(detail or f"the site answered {e.code}"), 409 if e.code == 409 else 502) from e
    except urllib.error.URLError as e:
        raise EditorError(f"could not reach the site: {e.reason}", 502) from e


def project_path(folder: str) -> Path:
    """The absolute project folder for a piece's project_dir; refuses anything outside wmv-hyperframes/videos."""
    if not folder:
        raise EditorError("This piece has no project folder recorded yet, so there is nothing to open.", 409)
    if not PROJECT_RE.match(folder) or ".." in Path(folder).parts:
        raise EditorError(f"unexpected project folder {folder!r}")
    path = (ROOT / folder).resolve()
    if (ROOT / "videos").resolve() not in path.parents:
        raise EditorError(f"{folder} is outside the videos folder")
    if not (path / "index.html").is_file():
        raise EditorError(f"There is no HyperFrames project at {folder} on this Mac.", 404)
    return path


# ── the copy taken before an edit ──

def skipped(rel: Path) -> bool:
    """True for a path the copy leaves alone (renders, caches, finished videos), at any depth."""
    return any(fnmatch.fnmatch(part, pattern) for part in rel.parts for pattern in SKIP_NAMES)


def edit_dir(piece: int) -> Path:
    return EDITS / str(piece)


def current_backup(piece: int) -> Path | None:
    marker = edit_dir(piece) / "current"
    if not marker.is_file():
        return None
    path = edit_dir(piece) / marker.read_text(encoding="utf-8").strip()
    return path if path.is_dir() else None


def take_backup(piece: int, project: Path) -> Path:
    """Copy the project aside unless this edit already has its copy (so the copy is always the pre-edit state)."""
    existing = current_backup(piece)
    if existing is not None:
        return existing
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = edit_dir(piece) / stamp
    shutil.copytree(project, target / "project", symlinks=True, ignore=SKIP)
    (target / "source").write_text(str(project), encoding="utf-8")
    (edit_dir(piece) / "current").write_text(stamp, encoding="utf-8")
    old = sorted(p for p in edit_dir(piece).iterdir() if p.is_dir())[:-KEEP_BACKUPS]
    for path in old:
        shutil.rmtree(path, ignore_errors=True)
    return target


def close_edit(piece: int) -> None:
    (edit_dir(piece) / "current").unlink(missing_ok=True)


def restore_backup(piece: int, project: Path) -> int:
    """Put every file of the pre-edit copy back and remove files the edit added. Returns the number of files restored."""
    backup = current_backup(piece)
    if backup is None:
        raise EditorError("There is no open edit to discard for this piece.", 409)
    if Path((backup / "source").read_text(encoding="utf-8")).resolve() != project:
        raise EditorError("The saved copy belongs to a different folder; nothing was changed.", 409)
    saved = backup / "project"
    kept = {p.relative_to(saved) for p in saved.rglob("*")}
    for path in sorted(project.rglob("*"), reverse=True):  # deepest first, so emptied folders can go too
        rel = path.relative_to(project)
        if skipped(rel) or rel in kept:
            continue
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    count = 0
    for src in saved.rglob("*"):
        dst = project / src.relative_to(saved)
        if src.is_symlink():
            if not dst.is_symlink():
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(os.readlink(src), dst)
        elif src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            count += 1
    close_edit(piece)
    return count


# ── Studio ──

def start_studio(project: Path) -> str:
    """Start HyperFrames Studio on one project (scripts/studio.sh stops the previous one) and return its URL."""
    script = ROOT / "scripts" / "studio.sh"
    if not script.is_file():
        raise EditorError("scripts/studio.sh is missing in wmv-hyperframes", 500)
    done = subprocess.run(["bash", str(script), str(project)], capture_output=True, text=True, timeout=120, check=False,
                          cwd=ROOT, env={**os.environ, "PATH": os.environ.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin"})
    found = STUDIO_URL_RE.search(done.stdout)
    if done.returncode != 0 or not found or found.group(1).endswith("#project/"):
        tail = " ".join((done.stdout + " " + done.stderr).split())[-300:]
        raise EditorError(f"Studio did not start: {tail or 'no output'}", 500)
    return found.group(1)


# ── actions ──

def piece_info(piece: int) -> dict:
    info = site("GET", f"pieces/{piece}/editor")
    if info.get("kind") != "video":
        raise EditorError("Only videos open in the editor.", 422)
    return info


def do_open(piece: int) -> str:
    info = piece_info(piece)
    project = project_path(info.get("project_dir") or "")
    take_backup(piece, project)
    return start_studio(project)


def do_render(piece: int) -> str:
    info = piece_info(piece)
    project_path(info.get("project_dir") or "")
    build = site("POST", f"pieces/{piece}/render-edit")
    close_edit(piece)  # this edit is now the video's state; the next Open takes a fresh copy
    return str(build.get("new_piece_code") or "a new piece")


def do_discard(piece: int) -> int:
    info = piece_info(piece)
    return restore_backup(piece, project_path(info.get("project_dir") or ""))


def describe(piece: int) -> list[str]:
    info = piece_info(piece)
    project = project_path(info.get("project_dir") or "")
    backup = current_backup(piece)
    return [f"piece {info.get('code')} ({info.get('key')})", f"project: {project}",
            f"open edit: {'yes, copy at ' + str(backup) if backup else 'no (Open would take a copy first)'}",
            f"open build on the site: {info.get('open_build') or 'none'}"]


# ── HTTP ──

def page(title: str, body: str, back: str) -> bytes:
    link = f'<p><a href="{html.escape(back, quote=True)}">Back to the idea</a></p>' if back else ""
    return (f"<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title>"
            "<body style='font:16px/1.5 system-ui;max-width:640px;margin:12vh auto;padding:0 16px;background:#0b0b0b;color:#eee'>"
            f"<h1 style='font-size:22px'>{html.escape(title)}</h1><p>{html.escape(body)}</p>{link}</body>").encode()


class Handler(BaseHTTPRequestHandler):
    server_version = "wmv-editor/1"

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {fmt % args}", flush=True)

    def from_site(self) -> str:
        """The Referer when it is a page of the WMV site, else ''."""
        referer = self.headers.get("Referer") or ""
        try:
            base, _ = load_env()
        except EditorError:
            return ""
        want, got = urllib.parse.urlsplit(base), urllib.parse.urlsplit(referer)
        if (got.scheme, got.netloc) == (want.scheme, want.netloc):
            return referer
        own = f"{HOST}:{self.server.server_address[1]}"  # this service's own confirmation page
        return base if (got.scheme, got.netloc) == ("http", own) else ""

    def send(self, status: int, body: bytes, kind: str = "text/html; charset=utf-8", location: str = "") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if location:
            self.send_header("Location", location)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 (http.server's name)
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/health":
            return self.send(200, b'{"ok": true}', "application/json")
        if url.path not in ("/open", "/render", "/discard"):
            return self.send(404, page("Not found", "Nothing here.", ""))
        back = self.from_site()
        if not back:
            return self.send(403, page("Open this from the WMV site", "Use the buttons on the Ideas page.", ""))
        query = urllib.parse.parse_qs(url.query)
        asked = query.get("back", [""])[0]  # the idea page to go back to; only a page of the site itself is used
        if asked.startswith(load_env()[0]):
            back = asked
        try:
            piece = int(query.get("piece", [""])[0])
        except ValueError:
            return self.send(400, page("No piece given", "The link is missing its piece number.", back))
        try:
            if url.path == "/open":
                return self.send(302, b"", location=do_open(piece))
            if url.path == "/render":
                code = do_render(piece)
                return self.send(200, page(f"Rendering {code}", "The Mac builder picks it up within five minutes and the new "
                                           "video appears on the idea for review. No AI run is used.", back))
            if query.get("sure", [""])[0] != "1":  # ask first: discarding loses the edits made in the editor
                yes = f"/discard?piece={piece}&sure=1&back={urllib.parse.quote(back, safe='')}"
                body = (page("Discard this edit?", "The project goes back to how it was before you opened the editor. "
                             "Edits made in the editor since then are lost.", back).decode()
                        .replace("</body>", f'<p><a href="{html.escape(yes, quote=True)}">Yes, put it back</a></p></body>'))
                return self.send(200, body.encode())
            count = do_discard(piece)
            return self.send(200, page("Edit discarded", f"{count} files were put back as they were before you opened the editor.", back))
        except EditorError as e:
            return self.send(e.status, page("That did not work", str(e), back))
        except Exception as e:  # noqa: BLE001 — the browser must get an answer
            return self.send(500, page("That did not work", f"{type(e).__name__}: {e}", back))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--check", type=int, metavar="PIECE", help="print what opening this piece would do; change nothing")
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args(argv)
    if args.check is not None:
        try:
            print("\n".join(describe(args.check)))
        except EditorError as e:
            print(f"cannot open: {e}", file=sys.stderr)
            return 1
        return 0
    server = ThreadingHTTPServer((HOST, args.port), Handler)
    print(f"wmv editor launcher on http://{HOST}:{args.port} (projects: {ROOT})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
