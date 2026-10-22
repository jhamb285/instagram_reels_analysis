"""Gemini calls for WMV (port of Kashify lib/viral/deconstruct/gemini-multimodal.ts).

- Media under WMV_INLINE_MAX_BYTES (~20 MB) goes inline; larger media goes through the
  Files API (uploaded per model attempt, deleted afterwards), as in reels_kg/api_client.py.
- Model chain: WMV_GEMINI_MODEL first, then WMV_GEMINI_FALLBACK_MODEL.
- JSON mode with a responseSchema; if a model rejects the schema, retry in plain JSON mode.
- WMV_MOCK_PROVIDERS=1 swaps in fixture responses (see mock_providers.py); never a real call.
- WMV_AI_PROVIDER=mac_claude sends the calls to headless Claude on the Mac instead (relay.py).
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import config

log = logging.getLogger("wmv.gemini")

FILE_ACTIVE_TIMEOUT_SECONDS = 360
FILE_POLL_SECONDS = 2.0
REQUEST_TIMEOUT_MS = 150_000


@dataclass
class Usage:
    model: str = ""
    prompt_tokens: int = 0
    output_tokens: int = 0


@dataclass
class GeminiResult:
    text: str
    usage: Usage = field(default_factory=Usage)
    used_schema: bool = True


@dataclass
class MediaPart:
    """A video/image part: either a file on disk (`path`) or bytes (`data`)."""

    mime_type: str
    path: Path | None = None
    data: bytes | None = None
    label: str = "media"
    start_offset: str | None = None
    end_offset: str | None = None

    def size(self) -> int:
        if self.data is not None:
            return len(self.data)
        return self.path.stat().st_size if self.path else 0


Part = MediaPart | str


class GeminiLike(Protocol):
    def multimodal_json(self, parts: list[Part], schema: dict | None, label: str,
                        temperature: float = 0.2, max_output_tokens: int = 16_384) -> GeminiResult: ...

    def text_json(self, prompt: str, schema: dict | None, label: str, temperature: float = 0.7,
                  max_output_tokens: int = 8192, system: str | None = None) -> GeminiResult: ...


class GeminiUnavailable(RuntimeError):
    """No API key configured (and mocks are off)."""


def model_candidates() -> list[str]:
    seen: list[str] = []
    for model in (config.WMV_GEMINI_MODEL, config.WMV_GEMINI_FALLBACK_MODEL):
        if model and model not in seen:
            seen.append(model)
    return seen


TRANSIENT_RETRIES = 3
TRANSIENT_BACKOFF_SECONDS = 4.0
_TRANSIENT_RE = re.compile(r"\b(?:429|500|503|504)\b|UNAVAILABLE|RESOURCE_EXHAUSTED|DEADLINE_EXCEEDED|high demand", re.I)


def is_transient(error: BaseException) -> bool:
    """Overload / rate-limit errors worth retrying on the same model (Gemini 503 'high demand' is common)."""
    return bool(_TRANSIENT_RE.search(str(error)))


def is_schema_rejection(error: BaseException) -> bool:
    message = str(error)
    return bool(re.search(r"response_schema|responseSchema|schema|INVALID_ARGUMENT", message, re.I)) and \
        not re.search(r"quota|429", message, re.I)


def estimate_cost_usd(prompt_tokens: int, output_tokens: int) -> float:
    return prompt_tokens / 1e6 * config.GEMINI_USD_PER_M_INPUT + output_tokens / 1e6 * config.GEMINI_USD_PER_M_OUTPUT


def _usage(response: Any, model: str) -> Usage:
    meta = getattr(response, "usage_metadata", None)
    prompt = getattr(meta, "prompt_token_count", None) or 0
    output = (getattr(meta, "candidates_token_count", None) or 0) + (getattr(meta, "thoughts_token_count", None) or 0)
    return Usage(model=model, prompt_tokens=int(prompt), output_tokens=int(output))


class GeminiClient:
    def __init__(self, api_key: str | None = None, sdk_client: Any = None, models: list[str] | None = None):
        self._api_key = api_key if api_key is not None else config.GEMINI_API_KEY
        self._sdk = sdk_client
        self.models = models or model_candidates()

    @property
    def sdk(self) -> Any:
        if self._sdk is None:
            if not self._api_key:
                raise GeminiUnavailable("Set GEMINI_API_KEY or GOOGLE_AI_STUDIO_KEY (or WMV_MOCK_PROVIDERS=1 for fixtures)")
            from google import genai
            from google.genai import types

            self._sdk = genai.Client(api_key=self._api_key, http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS))
        return self._sdk

    # ── Files API (large media) ──

    def _upload(self, part: MediaPart) -> Any:
        from google.genai import types

        if part.path is None:
            raise ValueError("Files API upload needs a path")
        file_obj = self.sdk.files.upload(file=part.path, config=types.UploadFileConfig(mime_type=part.mime_type))
        deadline = time.time() + FILE_ACTIVE_TIMEOUT_SECONDS
        while "PROCESSING" in str(file_obj.state):
            if time.time() > deadline:
                raise RuntimeError(f"Gemini file processing timed out for {part.label}")
            time.sleep(FILE_POLL_SECONDS)
            file_obj = self.sdk.files.get(name=file_obj.name)
        if "ACTIVE" not in str(file_obj.state):
            raise RuntimeError(f"Gemini file state {file_obj.state} for {part.label}")
        return file_obj

    def _delete(self, name: str) -> None:
        try:
            self.sdk.files.delete(name=name)
        except Exception:  # noqa: BLE001 — best-effort cleanup
            pass

    def _build_parts(self, parts: list[Part], uploaded: list[str]) -> list[Any]:
        from google.genai import types

        out: list[Any] = []
        for part in parts:
            if isinstance(part, str):
                out.append(types.Part.from_text(text=part))
                continue
            meta = None
            if part.start_offset or part.end_offset:
                meta = types.VideoMetadata(start_offset=part.start_offset, end_offset=part.end_offset)
            if part.size() <= config.WMV_INLINE_MAX_BYTES:
                data = part.data if part.data is not None else part.path.read_bytes()  # type: ignore[union-attr]
                out.append(types.Part(inline_data=types.Blob(mime_type=part.mime_type, data=data), video_metadata=meta))
            else:
                file_obj = self._upload(part)
                uploaded.append(file_obj.name)
                out.append(types.Part(file_data=types.FileData(file_uri=file_obj.uri, mime_type=part.mime_type),
                                      video_metadata=meta))
        return out

    def _generate(self, model: str, contents: Any, schema: dict | None, temperature: float,
                  max_output_tokens: int, system: str | None) -> GeminiResult:
        from google.genai import types

        def run(with_schema: bool) -> GeminiResult:
            cfg = types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=schema if (with_schema and schema) else None,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                system_instruction=system,
            )
            response = self.sdk.models.generate_content(model=model, contents=contents, config=cfg)
            text = response.text or ""
            if not text:
                raise RuntimeError("Gemini returned an empty response.")
            return GeminiResult(text=text, usage=_usage(response, model), used_schema=with_schema and bool(schema))

        try:
            return run(True)
        except Exception as error:  # noqa: BLE001
            if not schema or not is_schema_rejection(error):
                raise
            log.warning("gemini schema fallback model=%s: %s", model, error)
            return run(False)

    def _with_models(self, label: str, call) -> GeminiResult:
        last: BaseException | None = None
        for model in self.models:
            for attempt in range(TRANSIENT_RETRIES + 1):
                try:
                    return call(model)
                except GeminiUnavailable:
                    raise
                except Exception as error:  # noqa: BLE001 — retry transient errors, then try the next model
                    last = error
                    log.warning("gemini %s failed on %s (attempt %d): %s", label, model, attempt + 1, error)
                    if not is_transient(error) or attempt == TRANSIENT_RETRIES:
                        break
                    time.sleep(TRANSIENT_BACKOFF_SECONDS * (2 ** attempt))
        raise RuntimeError(f"{label}: every Gemini model failed ({', '.join(self.models)}): {last}") from last

    def multimodal_json(self, parts: list[Part], schema: dict | None, label: str,
                        temperature: float = 0.2, max_output_tokens: int = 16_384) -> GeminiResult:
        def call(model: str) -> GeminiResult:
            uploaded: list[str] = []
            try:
                contents = self._build_parts(parts, uploaded)
                return self._generate(model, contents, schema, temperature, max_output_tokens, None)
            finally:
                for name in uploaded:
                    self._delete(name)

        return self._with_models(label, call)

    def text_json(self, prompt: str, schema: dict | None, label: str, temperature: float = 0.7,
                  max_output_tokens: int = 8192, system: str | None = None) -> GeminiResult:
        return self._with_models(
            label, lambda model: self._generate(model, prompt, schema, temperature, max_output_tokens, system))


def get_gemini() -> GeminiLike:
    if config.WMV_MOCK_PROVIDERS:
        from .mock_providers import MockGemini

        return MockGemini()
    if config.WMV_AI_PROVIDER == "mac_claude":
        from .relay import RelayClient

        return RelayClient()
    return GeminiClient()


def parse_json_object(text: str) -> dict:
    """Port of parseAiJsonObject: tolerate ```json fences and leading/trailing prose."""
    import json

    raw = (text or "").strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", raw, re.S)
    if fence:
        raw = fence.group(1)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("model output contains no JSON object") from None
        data = json.loads(raw[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("model output must be a JSON object")
    return data
