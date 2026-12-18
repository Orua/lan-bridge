import asyncio
import base64
import io
import json
import wave
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from websockets.exceptions import ConnectionClosedError

from code_cn_bridge import live, server
from code_cn_bridge.access_control import BridgePrincipal, get_access_key_store
from code_cn_bridge.config import Config


SPEECH = b"\x00\x20" * 200
TAIL = b"\x00\x10" * 20


def audio_delta(pcm):
    return {"type": "session.output_audio.delta", "delta": base64.b64encode(pcm).decode()}


class LivePeer:
    def __init__(self):
        self.startup_events = [{"type": "session.started"}, audio_delta(SPEECH)]
        self.close_events = [audio_delta(TAIL), {"type": "session.closed", "reason": "close_requested"}]
        self.connections = []
        self.closed = 0

    @asynccontextmanager
    async def connect(self, route):
        assert route.api_key
        self.connections.append([])
        pending = asyncio.Queue()
        commands = self.connections[-1]

        class Connection:
            async def send(_, raw):
                event = json.loads(raw)
                commands.append(event)
                events = {
                    "session.start": self.startup_events,
                    "session.close": self.close_events,
                }.get(event["type"], [])
                for server_event in events:
                    if isinstance(server_event, Exception):
                        await pending.put(server_event)
                    else:
                        await pending.put(json.dumps(server_event))

            async def recv(_):
                event = await pending.get()
                if isinstance(event, Exception):
                    raise event
                return event

        try:
            yield Connection()
        finally:
            self.closed += 1


@pytest.fixture
def bridge(monkeypatch, tmp_path):
    cfg = Config(tmp_path / "absent.yaml")
    cfg.data["access_control"] = {"enabled": True, "store_path": str(tmp_path / "access.json")}
    cfg.data["providers"] = {"openai_api": {"base_url": "https://api.openai.com/v1", "api_key": "mock"}}
    cfg.data["model_mapping"] = {
        "narrator": {"provider": "openai_api", "target": "gpt-live-1.1"},
        "classic": {"provider": "openai_api", "target": "gpt-live-1"},
        "disabled": {"provider": "openai_api", "target": "gpt-live-1", "enabled": False},
        "other": {"provider": "openai_api", "target": "ordinary-text"},
    }
    cfg.data["live"] = {"default_model": "narrator"}
    cfg.data["server"]["auto_refresh_catalog"] = False
    key, _ = get_access_key_store(cfg).create("Fixture", ["*"])
    monkeypatch.setattr(server, "get_config", lambda: cfg)
    monkeypatch.setattr("code_cn_bridge.config.get_config", lambda: cfg)
    peer = LivePeer()
    monkeypatch.setattr(live, "_connect_live", peer.connect)
    monkeypatch.setattr(live, "FIRST_AUDIO_TIMEOUT", 0.04)
    monkeypatch.setattr(live, "TAIL_QUIET", 0.02)
    monkeypatch.setattr(live, "CLOSE_TIMEOUT", 0.06)
    return cfg, {"Authorization": f"Bearer {key}"}, peer


def test_speech_voices_formats_and_tail_through_app(bridge):
    cfg, headers, peer = bridge
    with TestClient(server.create_app(), client=("127.0.0.1", 50000)) as client:
        response = client.post("/v1/audio/speech", headers=headers, json={
            "input": "早上好。", "voice": "marin", "language": "普通话", "instructions": "温和",
        })
        raw = client.post("/v1/audio/speech", headers=headers, json={
            "model": "classic", "input": "再见。", "voice": "cedar",
            "response_format": "pcm", "sample_rate": 16000,
        })
        logs = client.get("/admin/api/logs").json()["logs"]

    speech_logs = [entry for entry in logs if entry["endpoint"] == "audio/speech"]
    assert len(speech_logs) == 2
    assert [(entry["model"], entry["details"]) for entry in speech_logs] == [
        ("classic", {"voice": "cedar", "audio_duration_seconds": 0.014}),
        ("narrator", {"voice": "marin", "audio_duration_seconds": 0.009}),
    ]
    assert all(entry["status_code"] == 200 and entry["elapsed_ms"] > 0 for entry in speech_logs)
    assert "早上好" not in str(speech_logs) and "温和" not in str(speech_logs)
    assert audio_delta(SPEECH)["delta"] not in str(speech_logs)

    assert response.status_code == 200 and response.headers["content-type"] == "audio/wav"
    with wave.open(io.BytesIO(response.content), "rb") as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (24000, 1, 2)
        assert wav.readframes(wav.getnframes()) == SPEECH + TAIL
    assert raw.status_code == 200 and raw.headers["x-audio-sample-rate"] == "16000"
    assert raw.content == SPEECH + TAIL
    sessions = [commands[0]["session"] for commands in peer.connections]
    assert [(s["model"], s["audio"]["output"]["voice"]) for s in sessions] == [
        ("gpt-live-1.1", "marin"), ("gpt-live-1", "cedar"),
    ]
    assert sessions[1]["audio"]["format"]["rate"] == 16000
    assert sessions[0]["input"][0]["content"][0]["text"].endswith("早上好。")
    assert "普通话" in sessions[0]["instructions"] and "温和" in sessions[0]["instructions"]
    assert peer.closed == 2


def test_authentication_discovery_and_model_permissions(bridge, monkeypatch):
    cfg, headers, peer = bridge
    client = TestClient(server.create_app(), client=("127.0.0.1", 50000))
    capability = "/v1/live/capabilities"
    assert client.get(capability).status_code == 401
    assert client.post("/v1/audio/speech", headers={"Authorization": "Bearer invalid"}).status_code == 401
    result = client.get(capability, headers=headers).json()
    assert result["default_model"] == "narrator"
    assert [model["id"] for model in result["models"]] == ["narrator", "classic"]
    assert {"marin", "cedar"}.issubset(result["voices"])
    assert client.post("/v1/audio/speech", headers=headers, json={
        "model": "disabled", "input": "Test",
    }).status_code == 404
    entry = client.get("/admin/api/logs").json()["logs"][0]
    assert entry["model"] == "disabled" and entry["status_code"] == 404
    assert entry["error"] == "live_model_not_found"
    assert entry["details"] == {"voice": "marin", "audio_duration_seconds": None}

    # Exercise scoped principals without changing the application's existing key policy.
    monkeypatch.setattr(live, "authenticate_bridge_headers", lambda *_: BridgePrincipal(
        "restricted", "", "", ("classic",),
    ))
    assert [model["id"] for model in client.get(capability, headers=headers).json()["models"]] == ["classic"]
    assert client.post("/v1/audio/speech", headers=headers, json={
        "model": "narrator", "input": "Test",
    }).status_code == 403
    assert not peer.connections


@pytest.mark.parametrize(("startup", "closing", "status", "code"), [
    ([{"type": "error", "error": {"code": "permission_denied", "message": "private"}}],
     None, 502, "live_upstream_access_error"),
    ([{"type": "session.started"}, audio_delta(bytes(400))], None, 504, "live_no_audio"),
    ([{"type": "session.started"}, audio_delta(SPEECH)], [], 504, "live_finalize_timeout"),
    ([{"type": "session.started"}, audio_delta(SPEECH)], [ConnectionClosedError(None, None)],
     502, "live_connection_failed"),
    ([{"type": "session.started"}, audio_delta(SPEECH), {"type": "session.closed", "reason": "content"}],
     None, 422, "live_content_rejected"),
])
def test_speech_rejects_errors_and_incomplete_audio(bridge, startup, closing, status, code):
    cfg, headers, peer = bridge
    peer.startup_events = startup
    if closing is not None:
        peer.close_events = closing
    app = FastAPI()
    app.include_router(live.create_live_router(lambda: cfg))
    result = TestClient(app).post("/v1/audio/speech", headers=headers, json={"input": "Test"})
    assert result.status_code == status
    assert result.json()["error"]["type"] == code
    assert "private" not in result.text
    assert peer.closed == 1


def test_websocket_handshake_alias_passthrough_and_close(bridge):
    cfg, headers, peer = bridge
    client = TestClient(server.create_app())
    path = "/v1/live/sessions"
    with pytest.raises((WebSocketDisconnect, WebSocketDenialResponse)):
        with client.websocket_connect(path):
            pass
    with client.websocket_connect(path, headers=headers) as ws:
        ws.send_json({"type": "session.start", "session": {"model": "other"}})
        assert ws.receive_json()["error"]["code"] == "live_model_not_found"
    with client.websocket_connect(path, headers=headers) as ws:
        audio = {"output": {"voice": "cedar"}, "format": {"type": "audio/pcma", "rate": 8000}}
        ws.send_json({"type": "session.start", "session": {"model": "classic", "audio": audio}})
        assert ws.receive_json()["type"] == "session.started"
        assert ws.receive_json() == audio_delta(SPEECH)
        ws.send_json({"type": "session.close"})
        assert ws.receive_json() == audio_delta(TAIL)
        assert ws.receive_json()["type"] == "session.closed"
    assert len(peer.connections) == 1
    startup = peer.connections[0][0]["session"]
    assert startup["model"] == "gpt-live-1" and startup["audio"] == audio
    assert startup["delegation"] == {"type": "client"}
    assert peer.closed == 1


def test_websocket_disconnect_releases_upstream(bridge):
    cfg, headers, peer = bridge
    app = FastAPI()
    app.include_router(live.create_live_router(lambda: cfg))

    async def run_session():
        incoming = asyncio.Queue()
        incoming.put_nowait({"type": "websocket.connect"})
        incoming.put_nowait({"type": "websocket.receive", "text": '{"type":"session.start","session":{}}'})

        async def send(message):
            if message["type"] == "websocket.send" and json.loads(message["text"])["type"] == "session.started":
                incoming.put_nowait({"type": "websocket.disconnect", "code": 1001})

        await asyncio.wait_for(app({
            "type": "websocket", "path": "/v1/live/sessions",
            "headers": [(b"authorization", headers["Authorization"].encode())],
            "query_string": b"", "server": ("127.0.0.1", 1), "scheme": "ws",
        }, incoming.get, send), timeout=1)

    asyncio.run(run_session())
    assert peer.closed == 1


def test_http_disconnect_cancels_generation(bridge):
    cfg, headers, peer = bridge
    peer.startup_events = [{"type": "session.started"}]
    app = FastAPI()
    app.include_router(live.create_live_router(lambda: cfg))

    async def run_request():
        messages = []
        body_sent = False

        async def receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": b'{"input":"Test"}', "more_body": False}
            while not peer.connections or not peer.connections[0]:
                await asyncio.sleep(0)
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)

        await asyncio.wait_for(app({
            "type": "http", "method": "POST", "path": "/v1/audio/speech",
            "headers": [(b"authorization", headers["Authorization"].encode())],
            "query_string": b"", "server": ("127.0.0.1", 1), "scheme": "http",
        }, receive, send), timeout=1)
        assert messages[0]["status"] == 499

    asyncio.run(run_request())
    assert peer.closed == 1
