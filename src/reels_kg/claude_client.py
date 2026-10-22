"""Claude Code as the reels-kg model: headless `claude -p` on the logged-in subscription, no API key.

Claude can't take a video file, so a video becomes frames (ffmpeg, at most CLAUDE_MAX_FRAMES)
plus a local whisper.cpp transcript, and Claude reads the frames with its Read tool.
Same interface as GoogleAIClient, plus ask_all(): one call answers every analysis prompt for a
post instead of one call per prompt.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import config
from .trim import get_duration

# (name → (prompt, system prompt or None))
Tasks = dict[str, tuple[str, str | None]]
Runner = Callable[[str, list[Path], Path, bool], str]

_ANSWER_RE = re.compile(r"^=== ANSWER: ([\w-]+) ===[ \t]*$", re.M)
# Claude Code's own session markers: a nested `claude -p` must not think it runs inside one
_NESTED_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "ANTHROPIC_API_KEY")


@dataclass
class PreparedMedia:
    """A post turned into files Claude can Read: video frames + transcript, or images."""

    work_dir: Path | None
    images: list[Path] = field(default_factory=list)
    frame_times: list[float] = field(default_factory=list)
    transcript: str = ""
    duration: float = 0.0

    @property
    def dirs(self) -> list[Path]:
        return sorted({p.parent for p in self.images})


def run_claude(prompt: str, add_dirs: list[Path], cwd: Path, read_tool: bool) -> str:
    """One headless Claude Code turn; returns the final text."""
    cmd = [
        config.CLAUDE_BIN, "-p", "--model", config.CLAUDE_MODEL, "--output-format", "json",
        "--no-session-persistence", "--strict-mcp-config", "--setting-sources", "project",
        "--disable-slash-commands",
    ]
    if read_tool:
        cmd += ["--tools", "Read", "--allowedTools", "Read"]
        for d in add_dirs:
            cmd += ["--add-dir", str(d)]
    else:
        cmd += ["--tools", ""]
    env = {k: v for k, v in os.environ.items() if k not in _NESTED_ENV}
    proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=str(cwd), env=env,
                          timeout=config.CLAUDE_TIMEOUT_SECONDS)
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude -p failed (exit {proc.returncode}): {(proc.stderr or proc.stdout)[-300:]}") from None
    if proc.returncode != 0 or data.get("is_error"):
        raise RuntimeError(f"claude -p error: {str(data.get('result') or proc.stderr)[-300:]}")
    return str(data.get("result") or "")


def parse_answers(text: str, names: list[str]) -> dict[str, str]:
    """Split a batched reply on `=== ANSWER: name ===` headers; missing answers come back empty."""
    answers = {name: "" for name in names}
    parts = _ANSWER_RE.split(text)
    for name, body in zip(parts[1::2], parts[2::2]):
        if name in answers:
            answers[name] = body.strip()
    return answers


def _media_block(media: PreparedMedia) -> str:
    if not media.frame_times:
        files = "\n".join(f"- {p}" for p in media.images)
        return f"The post is {len(media.images)} image(s), in order. Read every file:\n{files}"
    frames = "\n".join(f"- {p} (t={t:.0f}s)" for p, t in zip(media.images, media.frame_times))
    return (
        f"The post is a short-form video ({media.duration:.0f}s). You can't play it, so it is given as\n"
        f"frames and a transcript. Read every frame file:\n{frames}\n\n"
        "Audio transcript (local speech-to-text with timestamps; may contain small errors):\n"
        f'"""\n{media.transcript or "(no speech detected)"}\n"""\n'
        "Only speech is available, not the music or sound effects: infer those from the visuals and pacing,\n"
        "and say they are inferred rather than inventing specifics."
    )


def build_batch_prompt(media: PreparedMedia, tasks: Tasks) -> str:
    blocks = []
    for name, (prompt, system) in tasks.items():
        role = f"Role for this task: {system}\n\n" if system else ""
        blocks.append(f"=== TASK: {name} ===\n{role}{prompt}")
    return (
        f"{_media_block(media)}\n\n"
        f"Answer each of the {len(tasks)} tasks below about this post. Answer every task exactly as it asks "
        "(when it asks for JSON, give only that JSON). Start each answer with its own header line "
        "`=== ANSWER: <task name> ===`, in the same order, with nothing before the first header.\n\n"
        + "\n\n".join(blocks)
    )


class ClaudeCodeClient:
    def __init__(self, runner: Runner | None = None):
        if runner is None and not shutil.which(config.CLAUDE_BIN):
            raise ValueError(f"Claude Code CLI not found ({config.CLAUDE_BIN}); install it or set REELS_LLM=gemini")
        self.run = runner or run_claude

    # ── media prep (replaces the Gemini uploads) ──

    def upload_video(self, path: str) -> PreparedMedia:
        work = Path(tempfile.mkdtemp(prefix=f"reels-{Path(path).stem}-"))
        duration = get_duration(path)
        interval = max(config.CLAUDE_MIN_FRAME_INTERVAL, duration / config.CLAUDE_MAX_FRAMES) if duration else 4.0
        subprocess.run(["ffmpeg", "-loglevel", "error", "-i", path, "-vf", f"fps=1/{interval:.2f},scale=512:-2",
                        "-frames:v", str(config.CLAUDE_MAX_FRAMES), str(work / "frame_%02d.jpg")],
                       check=True, capture_output=True)
        frames = sorted(work.glob("frame_*.jpg"))
        return PreparedMedia(work_dir=work, images=frames, frame_times=[i * interval for i in range(len(frames))],
                             transcript=self._transcribe(path, work), duration=duration)

    def _transcribe(self, path: str, work: Path) -> str:
        wav = work / "audio.wav"
        extract = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", path, "-ar", "16000", "-ac", "1", str(wav)],
                                 capture_output=True)
        if extract.returncode != 0 or not wav.exists():
            return ""  # no audio track
        out = subprocess.run([config.WHISPER_BIN, "-m", str(config.WHISPER_MODEL), "-l", "auto", "-np", "-f", str(wav)],
                             capture_output=True, text=True)
        return out.stdout.strip() if out.returncode == 0 else ""

    def upload_images(self, paths: list[str]) -> list[PreparedMedia]:
        return [PreparedMedia(work_dir=None, images=[Path(p).resolve()]) for p in paths]

    def delete_file(self, media: PreparedMedia) -> None:
        if media.work_dir:
            shutil.rmtree(media.work_dir, ignore_errors=True)

    def wait_between_calls(self) -> None:
        pass  # no per-minute quota to pace

    # ── questions ──

    def ask_all(self, media: PreparedMedia | list[PreparedMedia], tasks: Tasks) -> dict[str, str]:
        media = _merge(media)
        reply = self.run(build_batch_prompt(media, tasks), media.dirs, media.dirs[0] if media.dirs else Path.cwd(), True)
        return parse_answers(reply, list(tasks))

    def analyze_with_video(self, video_file: PreparedMedia, prompt: str, system: str | None = None,
                           max_tokens: int = 1024, disable_thinking: bool = True) -> str:
        return self.ask_all(video_file, {"answer": (prompt, system)})["answer"]

    def analyze_with_images(self, image_files: list[PreparedMedia], prompt: str, system: str | None = None,
                            max_tokens: int = 1024, disable_thinking: bool = True) -> str:
        return self.ask_all(image_files, {"answer": (prompt, system)})["answer"]

    def analyze_text(self, prompt: str, system: str | None = None, max_tokens: int = 2048,
                     disable_thinking: bool = False) -> str:
        full = f"{system}\n\n{prompt}" if system else prompt
        return self.run(full, [], Path(tempfile.gettempdir()), False)


def _merge(media: PreparedMedia | list[PreparedMedia]) -> PreparedMedia:
    if isinstance(media, PreparedMedia):
        return media
    return PreparedMedia(work_dir=None, images=[p for m in media for p in m.images])
