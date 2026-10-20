"""Gemini multimodal/text client with a fake google-genai SDK (no network)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from reels_kg.wmv import config
from reels_kg.wmv import gemini as gm


class FakeModels:
    def __init__(self, behaviour):
        self.behaviour = behaviour  # list of callables(model, contents, config) -> response | raise
        self.calls = []

    def generate_content(self, model, contents, config):
        self.calls.append((model, contents, config))
        return self.behaviour.pop(0)(model, contents, config)


class FakeFiles:
    def __init__(self):
        self.uploaded, self.deleted, self.gets = [], [], 0

    def upload(self, file, config):
        self.uploaded.append(file)
        return SimpleNamespace(name="files/1", state="PROCESSING", uri="gs://x")

    def get(self, name):
        self.gets += 1
        return SimpleNamespace(name=name, state="ACTIVE", uri="gs://x")

    def delete(self, name):
        self.deleted.append(name)


def ok(text='{"a": 1}', prompt=100, output=20):
    return lambda m, c, cfg: SimpleNamespace(
        text=text, usage_metadata=SimpleNamespace(prompt_token_count=prompt, candidates_token_count=output,
                                                  thoughts_token_count=5))


def fail(message):
    def _raise(m, c, cfg):
        raise RuntimeError(message)
    return _raise


def client(behaviour, models=("primary", "fallback")):
    sdk = SimpleNamespace(models=FakeModels(behaviour), files=FakeFiles())
    return gm.GeminiClient(api_key="k", sdk_client=sdk, models=list(models)), sdk


def test_text_json_returns_text_and_usage():
    c, sdk = client([ok()])
    result = c.text_json("hi", {"type": "OBJECT"}, "t")
    assert result.text == '{"a": 1}' and result.usage.prompt_tokens == 100 and result.usage.output_tokens == 25
    assert sdk.models.calls[0][2].response_mime_type == "application/json"


def test_model_fallback_on_error():
    c, sdk = client([fail("400 INVALID_ARGUMENT boom"), ok()])
    assert c.text_json("hi", None, "t").usage.model == "fallback"
    assert [call[0] for call in sdk.models.calls] == ["primary", "fallback"]


def test_all_models_failing_raises():
    c, _ = client([fail("x"), fail("y")])
    with pytest.raises(RuntimeError, match="every Gemini model failed"):
        c.text_json("hi", None, "t")


def test_schema_rejection_retries_without_schema():
    c, sdk = client([fail("INVALID_ARGUMENT: response_schema"), ok()])
    result = c.text_json("hi", {"type": "OBJECT"}, "t")
    assert result.used_schema is False and sdk.models.calls[1][2].response_schema is None


def test_quota_errors_are_not_schema_rejections():
    assert not gm.is_schema_rejection(RuntimeError("429 quota INVALID_ARGUMENT schema"))


def test_empty_response_moves_to_next_model():
    c, _ = client([ok(text=""), ok()])
    assert c.text_json("hi", None, "t").usage.model == "fallback"


def test_inline_media_under_limit(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"\x00" * 100)
    c, sdk = client([ok()])
    c.multimodal_json([gm.MediaPart("video/mp4", path=video), "prompt"], None, "m")
    contents = sdk.models.calls[0][1]
    assert contents[0].inline_data.data == b"\x00" * 100 and not sdk.files.uploaded


def test_large_media_goes_through_files_api_and_is_deleted(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WMV_INLINE_MAX_BYTES", 10)
    monkeypatch.setattr(gm, "FILE_POLL_SECONDS", 0)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"\x00" * 100)
    c, sdk = client([ok()])
    c.multimodal_json([gm.MediaPart("video/mp4", path=video, start_offset="0s", end_offset="600s"), "p"], None, "m")
    part = sdk.models.calls[0][1][0]
    assert part.file_data.file_uri == "gs://x" and part.video_metadata.end_offset == "600s"
    assert sdk.files.uploaded == [video] and sdk.files.deleted == ["files/1"] and sdk.files.gets == 1


def test_files_are_deleted_even_when_generation_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WMV_INLINE_MAX_BYTES", 10)
    monkeypatch.setattr(gm, "FILE_POLL_SECONDS", 0)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"\x00" * 100)
    c, sdk = client([fail("x")], models=("only",))
    with pytest.raises(RuntimeError):
        c.multimodal_json([gm.MediaPart("video/mp4", path=video)], None, "m")
    assert sdk.files.deleted == ["files/1"]


def test_failed_file_state_raises(tmp_path):
    c, sdk = client([])
    sdk.files.upload = lambda file, config: SimpleNamespace(name="f", state="FAILED", uri="")
    with pytest.raises(RuntimeError, match="state"):
        c._upload(gm.MediaPart("video/mp4", path=tmp_path))


def test_upload_needs_a_path():
    c, _ = client([])
    with pytest.raises(ValueError):
        c._upload(gm.MediaPart("video/mp4", data=b"x"))


def test_bytes_media_part_size():
    assert gm.MediaPart("image/jpeg", data=b"abc").size() == 3


def test_missing_key_raises_unavailable(monkeypatch):
    c = gm.GeminiClient(api_key="")
    with pytest.raises(gm.GeminiUnavailable):
        c.text_json("hi", None, "t")


def test_key_falls_back_to_google_ai_studio_key(monkeypatch):
    import importlib

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_AI_STUDIO_KEY", "studio-key")
    reloaded = importlib.reload(config)
    try:
        assert reloaded.GEMINI_API_KEY == "studio-key"
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_model_candidates_dedupe(monkeypatch):
    monkeypatch.setattr(config, "WMV_GEMINI_MODEL", "gemini-2.5-flash")
    monkeypatch.setattr(config, "WMV_GEMINI_FALLBACK_MODEL", "gemini-2.5-flash")
    assert gm.model_candidates() == ["gemini-2.5-flash"]


def test_get_gemini_mock_and_real(monkeypatch):
    monkeypatch.setattr(config, "WMV_MOCK_PROVIDERS", True)
    assert type(gm.get_gemini()).__name__ == "MockGemini"
    monkeypatch.setattr(config, "WMV_MOCK_PROVIDERS", False)
    assert isinstance(gm.get_gemini(), gm.GeminiClient)


def test_estimate_cost_usd(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_USD_PER_M_INPUT", 1.0)
    monkeypatch.setattr(config, "GEMINI_USD_PER_M_OUTPUT", 2.0)
    assert gm.estimate_cost_usd(1_000_000, 500_000) == 2.0


@pytest.mark.parametrize("text,expected", [('{"a":1}', {"a": 1}), ('```json\n{"a":1}\n```', {"a": 1}),
                                           ('Sure! {"a":1} done', {"a": 1})])
def test_parse_json_object(text, expected):
    assert gm.parse_json_object(text) == expected


@pytest.mark.parametrize("text", ["nothing", "[1, 2]"])
def test_parse_json_object_rejects(text):
    with pytest.raises(ValueError):
        gm.parse_json_object(text)


def test_transient_errors_retry_same_model_then_succeed(monkeypatch):
    from reels_kg.wmv import gemini as g

    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    client = object.__new__(g.GeminiClient)
    client.models = ["m1", "m2"]
    calls = []

    def call(model):
        calls.append(model)
        if len(calls) < 3:
            raise RuntimeError("503 UNAVAILABLE. This model is currently experiencing high demand.")
        return "ok"

    assert client._with_models("t", call) == "ok"
    assert calls == ["m1", "m1", "m1"]


def test_non_transient_errors_move_to_next_model(monkeypatch):
    from reels_kg.wmv import gemini as g

    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    client = object.__new__(g.GeminiClient)
    client.models = ["m1", "m2"]
    calls = []

    def call(model):
        calls.append(model)
        if model == "m1":
            raise RuntimeError("404 NOT_FOUND model retired")
        return "ok"

    assert client._with_models("t", call) == "ok"
    assert calls == ["m1", "m2"]
