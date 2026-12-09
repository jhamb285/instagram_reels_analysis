"""Fakes for the builder tests: an HTTP server that speaks docs/builder-api.md, a command runner that never runs real tools,
and a fake wmv-hyperframes project folder."""
from __future__ import annotations

import hashlib
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PROBE_OK = {"streams": [{"codec_type": "video", "width": 1080, "height": 1920, "r_frame_rate": "30/1"},
                        {"codec_type": "audio"}], "format": {"duration": "36.0"}}


class FakeServer:
    """Records every request; serves queued builds on claim; assembles uploads and checks them against the announced sha256."""

    def __init__(self) -> None:
        self.queue: list[dict] = []
        self.requests: list[tuple[str, str, object]] = []
        self.files: dict[tuple[int, str], bytes] = {}
        self.uploads: dict[str, dict] = {}
        self.chunk_size = 524288
        self.limits = {"builds_today": 0, "cap": 6}
        self.cancel = False
        self.heartbeat_status = 200
        self.fail_chunk_once: dict[int, int] = {}  # chunk index -> status to answer once
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: object) -> None:  # silence
                pass

            def _body(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def _send(self, status: int, payload: object = None) -> None:
                data = b"" if status == 204 else json.dumps(payload if payload is not None else {}).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                self._route("GET")

            def do_POST(self) -> None:
                self._route("POST")

            def do_PUT(self) -> None:
                self._route("PUT")

            def _route(self, method: str) -> None:
                assert self.headers.get("Authorization") == "Bearer test-token"
                path = self.path.split("/api/builds/", 1)[1]
                raw = self._body()
                is_json = self.headers.get("Content-Type") == "application/json"
                body = json.loads(raw or b"{}") if is_json else raw
                outer.requests.append((method, path, body))
                self._send(*outer.answer(method, path, body))

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=lambda: self.httpd.serve_forever(poll_interval=0.01), daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}/"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def answer(self, method: str, path: str, body: object) -> tuple[int, object]:
        if path == "limits":
            return 200, self.limits
        if path == "claim":
            return (200, {"build": self.queue.pop(0)}) if self.queue else (204, None)
        m = re.fullmatch(r"(\d+)/heartbeat", path)
        if m:
            return (409, {"detail": "not yours"}) if self.heartbeat_status == 409 else (200, {"cancelled": self.cancel})
        m = re.fullmatch(r"(\d+)/files/([^/]+)/start", path)
        if m:
            uid = f"u{len(self.uploads)}"
            self.uploads[uid] = {"build": int(m.group(1)), "name": m.group(2), "size": body["size"], "sha": body["sha256"], "chunks": {}}
            return 200, {"upload_id": uid, "chunk_size": self.chunk_size}
        m = re.fullmatch(r"(\d+)/files/([^/]+)/(u\d+)/(\d+)", path)
        if m:
            index = int(m.group(4))
            if self.fail_chunk_once.get(index):
                return self.fail_chunk_once.pop(index), {"detail": "too big"}
            self.uploads[m.group(3)]["chunks"][index] = body
            return 200, {}
        m = re.fullmatch(r"(\d+)/files/([^/]+)/(u\d+)/finish", path)
        if m:
            up = self.uploads[m.group(3)]
            data = b"".join(up["chunks"][i] for i in sorted(up["chunks"]))
            if len(data) != up["size"] or hashlib.sha256(data).hexdigest() != up["sha"]:
                return 400, {"detail": "checksum mismatch"}
            self.files[(up["build"], up["name"])] = data
            return 200, {"name": up["name"], "bytes": len(data)}
        if re.fullmatch(r"\d+/(storyboard|finish)", path):
            return 200, {}
        if re.fullmatch(r"\d+/video", path):
            return 200, {"piece_code": "17.5"}
        if re.fullmatch(r"\d+/carousel", path):
            return 200, {"piece_code": "17.6"}
        return 404, {"detail": "no such route"}

    def calls(self, suffix: str) -> list[object]:
        pattern = re.compile(r"\d+" + re.escape(suffix))
        return [b for _, p, b in self.requests if pattern.fullmatch(p)]

    def paths(self) -> list[str]:
        return [f"{m} {p}" for m, p, _ in self.requests]


class FakeRunner:
    """Stands in for wmv_builder.Runner: records each command and makes the files the real tool would make."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.calls: list[dict] = []
        self.fail_on: str | None = None       # substring of the joined argv that makes the command exit 1
        self.mutate_on_vo = True
        self.probe = PROBE_OK
        self.claude_writer = None             # callable(argv, input_text) -> stdout
        self.running_heavy = False            # pgrep answer

    def __call__(self, argv: list[str], cwd=None, env=None, timeout: float = 0, stage: str = "", input_text=None):
        from wmv_builder import Result
        self.calls.append({"argv": list(argv), "cwd": cwd, "env": env or {}, "stage": stage, "timeout": timeout, "input": input_text})
        text = " ".join(argv)
        if self.fail_on and self.fail_on in text:
            return Result(1, f"boom in {argv[0]}")
        if argv[0] == "pgrep":
            return Result(0 if self.running_heavy else 1)
        if argv[0] == "ffprobe":
            return Result(0, json.dumps(self.probe))
        if "build-vo.mjs" in text and self.mutate_on_vo:
            self._touch(Path(cwd) / "videos/WMV_Explainer/audio/vo/l01.mp3", b"NEWVOICE")
            self._touch(Path(cwd) / "videos/WMV_Explainer/index.html", b"<html>new vo block</html>")
        if argv[0] == "claude":
            return Result(0, self.claude_writer(argv, input_text) if self.claude_writer else "")
        if argv[0] == "scripts/hf-serial.sh":
            self._snapshots(Path(argv[1]), argv[argv.index("--at") + 1])
        elif "--output" in argv:
            self._touch(Path(argv[argv.index("--output") + 1]), b"RAWVIDEO")
        elif argv[:3] == ["npm", "run", "master"]:
            self._touch(Path(argv[-1]), b"MASTERED")
        elif "build-hook-cuts.sh" in text:
            self._hook_cuts(argv, env or {})
        elif argv[0] == "ffmpeg":
            self._touch(Path(argv[-1]), b"JPG")
        return Result(0, "ok")

    def _touch(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def _snapshots(self, proj: Path, at: str) -> None:
        for i, t in enumerate(at.split(",")):
            self._touch(proj / "snapshots" / f"frame-{i:02d}-at-{t}s.png", b"PNG")

    def _hook_cuts(self, argv: list[str], env: dict) -> None:
        if argv[-1].endswith("build-hook-cuts.sh"):   # the Vox2 script has no arguments
            self._touch(self.root / "videos/renders/vox2/WMV_Vox2_guess_dubai_hookB.mp4", b"VOX2HOOKB")
        elif argv[-1] == "cut":
            self._touch(self.root / f"videos/renders/hooks/WMV_Explainer_{env.get('CITY', 'dubai')}_hook{argv[-2].upper()}.mp4", b"NEWHOOK")

    def argvs(self) -> list[list[str]]:
        return [c["argv"] for c in self.calls]

    def joined(self) -> list[str]:
        return [" ".join(c["argv"]) for c in self.calls]


def vo_scripts() -> dict:
    return {
        "_source": "test",
        "videos": {
            "explainer": {"dir": "WMV_Explainer", "voice": "alice", "lines": [
                {"at": 0.3, "by": 3.0, "text": "Where do tonight's plans actually live?"},
                {"at": 3.4, "by": 8.9, "text": "In venues' stories. Scattered everywhere.", "vo": False},
                {"at": 9.0, "by": 14.0, "text": "We have {{venues_scanned}} venues.", "say": "We have three hundred venues."}],
                "hooks": {"a": {"frames": 192, "lines": [{"at": 0.25, "by": 6.0, "text": "Guess how many venues."}]}}},
            "vox2-guess": {"dir": "WMV_Vox2/guess", "slug": "WMV_Vox2_guess", "voice": "matilda", "lines": [
                {"at": 0.3, "by": 3.5, "text": "Guess how many."}, {"at": 5.0, "by": 9.0, "text": "Here is the number."}],
                "hooks": {"b": {"lines": [{"at": 0.3, "by": 6.0, "text": "How many do you follow?"}]}}},
        },
    }


def make_project(tmp: Path) -> Path:
    """A tiny wmv-hyperframes folder: vo-scripts.json, two project folders with the files build-vo rewrites, one finished video."""
    root = tmp / "wmv-hyperframes"
    (root / "videos/_series").mkdir(parents=True)
    (root / "videos/_series/vo-scripts.json").write_text(json.dumps(vo_scripts(), indent=1, ensure_ascii=False) + "\n")
    for d in ("WMV_Explainer", "WMV_Vox2/guess"):
        p = root / "videos" / d
        (p / "compositions").mkdir(parents=True)
        (p / "audio/vo").mkdir(parents=True)
        (p / "index.html").write_text("<html>old vo block</html>")
        (p / "compositions/vo-captions.html").write_text("old captions")
        (p / "audio/vo/l01.mp3").write_bytes(b"OLDVOICE")
        (p / "hooks/a").mkdir(parents=True)
        (p / "hooks/a/index.html").write_text("<html>hook</html>")
    (root / "videos/renders/hooks").mkdir(parents=True)
    (root / "videos/renders/WMV_Explainer_dubai.mp4").write_bytes(b"OLDVIDEO")
    (root / "videos/renders/hooks/WMV_Explainer_dubai_hookA.mp4").write_bytes(b"OLDHOOK")
    (root / "videos/renders/vox2").mkdir(parents=True)
    (root / "videos/renders/vox2/WMV_Vox2_guess_dubai_hookB.mp4").write_bytes(b"OLDVOX2")
    return root


def make_build(**over: object) -> dict:
    build = {
        "id": 41, "kind": "reel_rebuild", "step": "storyboard", "path": "voice",
        "idea": {"id": 63, "code": "I-063", "title": "Guess the number"},
        "piece": {"code": "17.2", "key": "WMV_Explainer_dubai", "city": "dubai", "cut": "full", "hook_id": None},
        "new_piece_code": "17.5",
        "script": {"id": 88, "version": 3, "kind": "reel", "build_key": "explainer", "project_dir": "videos/WMV_Explainer",
                   "draft": {"lines": [{"n": 1, "say": "Where do tonight's plans live?", "voiced": True, "at": 0.3, "dur": 2.5},
                                       {"n": 3, "say": "We have three hundred venues.", "caption": "We have {{venues_scanned}} venues.", "voiced": True, "at": 9.0, "dur": 4.0}]}},
        "previous_draft": {"lines": []},
        "changes": [{"target": "line 1", "field": "say", "before": "x", "after": "Where do tonight's plans live?"}],
        "storyboard": None, "limits": {"builds_today": 1, "cap": 6},
    }
    build.update(over)
    return build


def make_carousel_build(**over: object) -> dict:
    """A claimed carousel match build as the site sends it (docs/builder-api.md): spec, reference pack, look sheet, image settings."""
    build = {
        "id": 41, "kind": "carousel", "step": "storyboard", "path": "match",
        "idea": {"id": 63, "code": "I-063", "title": "Then and now"},
        "piece": None, "new_piece_code": None,
        "script": {"id": 88, "version": 2, "kind": "carousel", "studio_id": "i10-then-and-now", "build_key": None, "project_dir": None,
                   "spec": {"id": "i10-then-and-now", "city": "dubai", "slides": [{"layout": "cover"}, {"layout": "type"}, {"layout": "close"}],
                            "match": {"ref": "DgI449MF0Wq", "carried_by": "pictures", "pictures": {"old": "an old street", "new": "a new skyline"}}}},
        "previous_draft": None, "changes": [], "storyboard": None, "limits": {"builds_today": 0, "cap": 6},
        "carousel": {"city": "dubai", "design": "panel-grid", "round": 1, "rejections": []},
        "reference": {"shortcode": "DgI449MF0Wq", "url": "https://www.instagram.com/p/DgI449MF0Wq/", "duration_s": None, "pictures": 3,
                      "look": {"carried_by": "pictures", "picture_style": "painted poster art", "slides": [{"n": 1, "grid": "split-2", "panels": ["a", "b"]}]}},
        "images": {"provider": "higgsfield", "cap": 24},
    }
    build.update(over)
    return build
