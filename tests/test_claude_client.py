"""Claude Code provider: batched prompt, answer parsing, and analyze_video through one call."""
from __future__ import annotations

from pathlib import Path

import pytest

from reels_kg import analysis, config, prompts
from reels_kg.claude_client import ClaudeCodeClient, PreparedMedia, build_batch_prompt, parse_answers
from reels_kg.pipeline import make_client

VIDEO_TASKS = ["categorize", "content_dna", "temporal", "quality", "audit", "transcript",
               "audio_describe", "audio_strategy", "display_name_gen"]


def _video_media(tmp_path: Path) -> PreparedMedia:
    frames = [tmp_path / "frame_01.jpg", tmp_path / "frame_02.jpg"]
    return PreparedMedia(work_dir=tmp_path, images=frames, frame_times=[0.0, 4.0],
                         transcript="[00:00.000 --> 00:02.000] having a common enemy", duration=8.0)


def _reply(answers: dict[str, str]) -> str:
    return "\n".join(f"=== ANSWER: {name} ===\n{text}" for name, text in answers.items())


def test_should_split_batched_reply_into_named_answers():
    reply = _reply({"categorize": '{"content_category": "marketing"}', "display_name_gen": "loyal-customers"})

    answers = parse_answers(reply, ["categorize", "display_name_gen"])

    assert answers == {"categorize": '{"content_category": "marketing"}', "display_name_gen": "loyal-customers"}


def test_should_return_empty_text_for_missing_answers():
    assert parse_answers(_reply({"a": "x"}), ["a", "b"]) == {"a": "x", "b": ""}


def test_should_ignore_unknown_answer_headers():
    assert parse_answers(_reply({"zzz": "x", "a": "y"}), ["a"]) == {"a": "y"}


def test_should_list_frames_with_times_and_transcript_in_prompt(tmp_path: Path):
    prompt = build_batch_prompt(_video_media(tmp_path), {"quality": ("Rate it.", None)})

    assert f"{tmp_path / 'frame_02.jpg'} (t=4s)" in prompt and "having a common enemy" in prompt


def test_should_put_system_prompt_inside_its_task(tmp_path: Path):
    prompt = build_batch_prompt(_video_media(tmp_path), {"audit": ("Audit it.", "You are a strategist.")})

    assert "=== TASK: audit ===\nRole for this task: You are a strategist.\n\nAudit it." in prompt


def test_should_answer_every_video_prompt_in_one_claude_call(tmp_path: Path, monkeypatch):
    calls: list[str] = []

    def runner(prompt: str, dirs, cwd, read_tool: bool) -> str:
        calls.append(prompt)
        return _reply({name: f"{name} answer" for name in VIDEO_TASKS} | {"display_name_gen": '"loyal-customers"'})

    client = ClaudeCodeClient(runner=runner)
    monkeypatch.setattr(client, "upload_video", lambda path: _video_media(tmp_path))
    monkeypatch.setattr(analysis, "get_duration", lambda path: 8.0)
    monkeypatch.setattr(analysis, "trim_if_needed", lambda src, max_seconds, dst: src)
    video = tmp_path / "reel.mp4"
    video.write_bytes(b"x")

    result = analysis.analyze_video(client, str(video), str(tmp_path))

    assert (len(calls), result.display_name, result.sections["audit"].text) == (1, "loyal-customers", "audit answer")


def test_should_keep_one_call_per_prompt_for_gemini_style_clients(tmp_path: Path):
    class SequentialClient:
        def __init__(self):
            self.prompts: list[str] = []

        def analyze_with_video(self, media, prompt, system=None, max_tokens=1024):
            self.prompts.append(prompt)
            return "x"

        def wait_between_calls(self):
            pass

    client = SequentialClient()

    analysis._ask_all(client, None, {"a": (prompts.CATEGORIZE, None, 1), "b": (prompts.QUALITY, None, 1)},
                      client.analyze_with_video)

    assert client.prompts == [prompts.CATEGORIZE, prompts.QUALITY]


def test_should_use_text_only_call_without_read_tool_for_extraction():
    seen: dict = {}

    def runner(prompt, dirs, cwd, read_tool):
        seen.update(prompt=prompt, read_tool=read_tool)
        return "{}"

    ClaudeCodeClient(runner=runner).analyze_text("extract this", system="be strict")

    assert seen == {"prompt": "be strict\n\nextract this", "read_tool": False}


def test_should_pick_claude_client_when_reels_llm_is_claude(monkeypatch):
    monkeypatch.setattr(config, "REELS_LLM", "claude")
    monkeypatch.setattr(config, "CLAUDE_BIN", "python3")  # any binary on PATH

    assert isinstance(make_client(), ClaudeCodeClient)


def test_should_fail_clearly_when_claude_cli_is_missing(monkeypatch):
    monkeypatch.setattr(config, "CLAUDE_BIN", "definitely-not-claude")

    with pytest.raises(ValueError, match="Claude Code CLI not found"):
        ClaudeCodeClient()
