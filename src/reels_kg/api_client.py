from __future__ import annotations

import time
from pathlib import Path

from google import genai
from google.genai import types

from . import config


class GoogleAIClient:
    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
    ):
        self.api_key = api_key or config.GOOGLE_AI_STUDIO_KEY
        if not self.api_key:
            raise ValueError("GOOGLE_AI_STUDIO_KEY not set")

        self.client = genai.Client(
            api_key=self.api_key,
            http_options=types.HttpOptions(timeout=60_000),
        )
        self.model_name = model or config.MODEL_PRIMARY

    UPLOAD_POLL_TIMEOUT_SECONDS = 360

    def _poll_file(self, file_obj: types.File, label: str) -> types.File:
        deadline = time.time() + self.UPLOAD_POLL_TIMEOUT_SECONDS
        consecutive_errors = 0
        while str(file_obj.state) in ("PROCESSING", "FileState.PROCESSING"):
            if time.time() > deadline:
                raise RuntimeError(f"{label} polling timed out after {self.UPLOAD_POLL_TIMEOUT_SECONDS}s")
            time.sleep(3)
            try:
                file_obj = self.client.files.get(name=file_obj.name)
                consecutive_errors = 0
            except Exception as e:
                consecutive_errors += 1
                if consecutive_errors >= 3:
                    raise RuntimeError(f"{label} polling failed after 3 errors: {e}")
        return file_obj

    def upload_video(self, path: str) -> types.File:
        video_file = self.client.files.upload(
            file=Path(path),
            config=types.UploadFileConfig(mime_type="video/mp4"),
        )
        video_file = self._poll_file(video_file, f"Video upload {Path(path).name}")
        if str(video_file.state) not in ("ACTIVE", "FileState.ACTIVE"):
            raise RuntimeError(f"Video upload failed with state: {video_file.state}")
        return video_file

    def upload_images(self, paths: list[str]) -> list[types.File]:
        mime_map = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
        files: list[types.File] = []
        for p in paths:
            ext = Path(p).suffix.lower()
            mime = mime_map.get(ext, "image/jpeg")
            f = self.client.files.upload(
                file=Path(p),
                config=types.UploadFileConfig(mime_type=mime),
            )
            f = self._poll_file(f, f"Image upload {Path(p).name}")
            if str(f.state) not in ("ACTIVE", "FileState.ACTIVE"):
                raise RuntimeError(f"Image upload failed for {p}: state={f.state}")
            files.append(f)
        return files

    def analyze_with_images(
        self,
        image_files: list[types.File],
        prompt: str,
        system: str | None = None,
        max_tokens: int = 1024,
        disable_thinking: bool = True,
    ) -> str:
        gen_config = self._make_config(max_tokens, system, disable_thinking)
        contents: list = list(image_files) + [prompt]

        model = self.model_name
        try:
            response = self.client.models.generate_content(
                model=model,
                contents=contents,
                config=gen_config,
            )
        except Exception:
            response = self.client.models.generate_content(
                model=config.MODEL_FALLBACK,
                contents=contents,
                config=gen_config,
            )

        return response.text

    def _make_config(
        self,
        max_tokens: int,
        system: str | None = None,
        disable_thinking: bool = False,
    ) -> types.GenerateContentConfig:
        kwargs: dict = {
            "max_output_tokens": max_tokens,
            "system_instruction": system,
        }
        if disable_thinking:
            kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        return types.GenerateContentConfig(**kwargs)

    def analyze_with_video(
        self,
        video_file: types.File,
        prompt: str,
        system: str | None = None,
        max_tokens: int = 1024,
        disable_thinking: bool = True,
    ) -> str:
        gen_config = self._make_config(max_tokens, system, disable_thinking)

        model = self.model_name
        try:
            response = self.client.models.generate_content(
                model=model,
                contents=[video_file, prompt],
                config=gen_config,
            )
        except Exception:
            response = self.client.models.generate_content(
                model=config.MODEL_FALLBACK,
                contents=[video_file, prompt],
                config=gen_config,
            )

        return response.text

    def analyze_text(
        self,
        prompt: str,
        system: str | None = None,
        max_tokens: int = 2048,
        disable_thinking: bool = False,
    ) -> str:
        gen_config = self._make_config(max_tokens, system, disable_thinking)

        response = self.client.models.generate_content(
            model=self.model_name,
            contents=prompt,
            config=gen_config,
        )
        return response.text or ""

    def delete_file(self, video_file: types.File) -> None:
        try:
            self.client.files.delete(name=video_file.name)
        except Exception:
            pass

    def wait_between_calls(self) -> None:
        time.sleep(config.API_DELAY_SECONDS)
