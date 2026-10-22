"""Mac relay: the server queues AI calls, the Mac agent answers them with headless Claude."""
from __future__ import annotations

import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from reels_kg.claude_client import PreparedMedia
from reels_kg.wmv import config, mac_agent, relay
from reels_kg.wmv.gemini import MediaPart, get_gemini
from reels_kg.wmv.routes import get_db
from reels_kg.wmv.relay_routes import router  # noqa: I001 — after routes, which includes it

TOKEN = "relay-token"
BEARER = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setattr(config, "WMV_API_TOKEN", TOKEN)
    monkeypatch.setattr(config, "WMV_AUTH_DISABLED", True)
    app = FastAPI()
    app.include_router(router, prefix="/wmv")
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _answer_when_queued(db_path, text: str) -> threading.Thread:
    def run():
        from reels_kg.wmv.db import WMVDB

        other = WMVDB(db_path)
        for _ in range(200):
            request = relay.claim(other, "test-mac")
            if request:
                relay.answer(other, request["id"], text=text)
                break
            time.sleep(0.02)
        other.close()

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def test_should_return_the_mac_answer_to_the_waiting_pipeline(db, monkeypatch):
    monkeypatch.setattr(relay, "POLL_SECONDS", 0.01)
    thread = _answer_when_queued(db.db_path, '{"ok": true}')

    result = relay.RelayClient(db.db_path).text_json("write it", {"type": "object"}, "wmv_script")
    thread.join()

    assert (result.text, result.usage.model) == ('{"ok": true}', relay.MODEL_LABEL)


def test_should_say_mac_offline_when_nobody_claims(db):
    request_id = relay.submit(db, "wmv_script", "p", None)

    with pytest.raises(relay.MacOffline):
        relay.wait(db, request_id, claim_timeout=0)


def test_should_pass_the_mac_error_on(db):
    request_id = relay.submit(db, "wmv_script", "p", None)
    relay.answer(db, relay.claim(db, "mac")["id"], error="claude -p error: limit")

    with pytest.raises(relay.RelayError, match="limit"):
        relay.wait(db, request_id)


def test_should_keep_media_paths_off_the_claim(db, tmp_path):
    video = tmp_path / "reel.mp4"
    video.write_bytes(b"x")
    prompt, media = relay._media([MediaPart(mime_type="video/mp4", path=video, label="reel"), "analyse"])
    relay.submit(db, "wmv_deconstruct", prompt, None, media=media)

    claimed = relay.claim(db, "mac")

    assert claimed["media"] == [{"index": 0, "mime_type": "video/mp4", "label": "reel", "end_offset": None}]


def test_should_use_relay_when_provider_is_mac_claude(monkeypatch):
    monkeypatch.setattr(config, "WMV_MOCK_PROVIDERS", False)
    monkeypatch.setattr(config, "WMV_AI_PROVIDER", "mac_claude")

    assert isinstance(get_gemini(), relay.RelayClient)


# ── API ──

def test_should_require_bearer_even_when_login_is_off(client):
    assert client.post("/wmv/api/relay/claim", json={}).status_code == 401


def test_should_hand_out_queued_request_on_claim(client, db):
    relay.submit(db, "wmv_style", "pick a style", {"type": "object"})

    request = client.post("/wmv/api/relay/claim", json={"agent": "mac"}, headers=BEARER).json()["request"]

    assert (request["label"], request["schema"]) == ("wmv_style", {"type": "object"})


def test_should_serve_media_of_a_claimed_request(client, db, tmp_path):
    video = tmp_path / "reel.mp4"
    video.write_bytes(b"video-bytes")
    relay.submit(db, "wmv_deconstruct", "p", None, media=[{"path": str(video), "mime_type": "video/mp4", "label": "r"}])
    request_id = relay.claim(db, "mac")["id"]

    assert client.get(f"/wmv/api/relay/{request_id}/media/0", headers=BEARER).content == b"video-bytes"


def test_should_refuse_media_of_an_unclaimed_request(client, db, tmp_path):
    video = tmp_path / "reel.mp4"
    video.write_bytes(b"v")
    request_id = relay.submit(db, "wmv_deconstruct", "p", None,
                              media=[{"path": str(video), "mime_type": "video/mp4", "label": "r"}])

    assert client.get(f"/wmv/api/relay/{request_id}/media/0", headers=BEARER).status_code == 404


def test_should_refuse_a_second_answer(client, db):
    relay.submit(db, "wmv_style", "p", None)
    request_id = relay.claim(db, "mac")["id"]
    client.post(f"/wmv/api/relay/{request_id}/answer", json={"text": "{}"}, headers=BEARER)

    assert client.post(f"/wmv/api/relay/{request_id}/answer", json={"text": "{}"}, headers=BEARER).status_code == 409


# ── Mac agent ──

class FakeApi:
    def __init__(self):
        self.answers: list[tuple] = []

    def media(self, request_id, index, dest):
        dest.write_bytes(b"v")
        return dest

    def answer(self, request_id, text=None, error=None):
        self.answers.append((request_id, text, error))


class FakeClient:
    def __init__(self, reply: str | Exception):
        self.reply, self.prompts = reply, []

    def upload_video(self, path):
        return PreparedMedia(work_dir=None, images=[], frame_times=[], transcript="hi", duration=10)

    def run(self, prompt, dirs, cwd, read_tool):
        self.prompts.append(prompt)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def delete_file(self, media):
        pass


def _request(**extra) -> dict:
    return {"id": 7, "label": "wmv_script", "prompt": "Write the script.", "system": None,
            "schema": {"type": "object", "properties": {"lines": {"type": "array"}}}, "media": [], **extra}


def test_should_put_the_schema_in_the_claude_prompt():
    prompt = mac_agent.build_prompt(_request(), None)

    assert '"lines"' in prompt and mac_agent.SCHEMA_NOTE.strip() in prompt


def test_should_post_claude_answer_back():
    api = FakeApi()

    mac_agent.handle(api, _request(), FakeClient('{"lines": []}'))

    assert api.answers == [(7, '{"lines": []}', None)]


def test_should_report_claude_failure_to_the_server():
    api = FakeApi()

    mac_agent.handle(api, _request(), FakeClient(RuntimeError("usage limit")))

    assert api.answers[0][2] == "RuntimeError: usage limit"


def test_should_give_claude_the_transcript_of_a_video():
    client = FakeClient("{}")

    mac_agent.handle(FakeApi(), _request(media=[{"index": 0, "mime_type": "video/mp4", "label": "r"}]), client)

    assert "hi" in client.prompts[0]
