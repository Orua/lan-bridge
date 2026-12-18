"""OpenAI Live WebSocket relay and bounded, one-shot speech rendering."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import re
import struct
import time
import wave
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus, WebSocketException

from .access_control import (
    BridgeAccessError,
    BridgePrincipal,
    authenticate_bridge_headers,
    require_model_access,
)
from .models import build_error_response

LIVE_URL = "wss://api.openai.com/v1/live/sessions"
LIVE_MODELS = re.compile(r"gpt-live-[a-zA-Z0-9][a-zA-Z0-9.-]*")
VOICE_NAMES = (
    "alloy ash ballad beacon bossa brise calandria cedar cinder compas coral delta "
    "destello echo flitz gleam halo harema hornero juni luciernaga marin meridian "
    "nira noeul nuri pearl quartz ripple sage shida shimmer sillage stone tempo "
    "verse vesper willow"
).split()
LIVE_FORMATS = [
    {"type": "audio/pcm", "rate": 24000},
    {"type": "audio/pcm", "rate": 16000},
    {"type": "audio/pcmu", "rate": 8000},
    {"type": "audio/pcma", "rate": 8000},
]
SPEECH_RATES = (24000, 16000)
DEFAULT_RATE = SPEECH_RATES[0]
DEFAULT_VOICE = "marin"
START_TIMEOUT = 10.0
FIRST_AUDIO_TIMEOUT = 12.0
SPEECH_TIMEOUT = 60.0
TAIL_QUIET = 2.0
CLOSE_TIMEOUT = 5.0
MAX_EVENT_BYTES = 2 * 1024 * 1024
MAX_SPEECH_BODY = 16 * 1024
MAX_AUDIO_SECONDS = 60
_wire_logger = logging.Logger("lan-bridge-live-wire", level=logging.CRITICAL + 1)


class LiveError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class LiveRoute:
    model: str
    api_key: str = field(repr=False)
    alias: str


class CustomVoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]


class SpeechRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None = None
    input: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
    voice: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)] | CustomVoice | None = None
    language: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)] | None = None
    instructions: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)] | None = None
    response_format: Literal["wav", "pcm"] = "wav"
    sample_rate: Literal[24000, 16000] = DEFAULT_RATE


class _OpenAIConnection(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        # The upstream bearer must remain on the fixed OpenAI origin.
        return exc


def _connect_live(route: LiveRoute):
    return _OpenAIConnection(
        LIVE_URL, additional_headers={"Authorization": f"Bearer {route.api_key}"},
        open_timeout=START_TIMEOUT, close_timeout=2, max_size=MAX_EVENT_BYTES,
        logger=_wire_logger,
    )


def _settings(config) -> dict:
    options = config.data.get("live", {})
    if not isinstance(options, dict):
        raise LiveError(503, "live_configuration_error", "Invalid Bridge Live settings")
    return options


def _principal(headers: Mapping[str, str], config) -> BridgePrincipal:
    try:
        principal = authenticate_bridge_headers(headers, config)
    except BridgeAccessError as exc:
        raise LiveError(exc.status_code, "bridge_auth_error", str(exc)) from None
    if not principal.key_id:
        raise LiveError(503, "bridge_auth_error", "Live requires managed Bridge access keys")
    return principal


def _live_models(config, principal: BridgePrincipal) -> dict[str, str]:
    provider_name = _settings(config).get("provider", "openai_api")
    if not isinstance(provider_name, str) or not provider_name.strip():
        raise LiveError(503, "live_configuration_error", "Invalid Bridge Live provider")
    models = {}
    aliases = dict.fromkeys((*config.model_mapping, *config.data.get("model_redirects", {})))
    for alias in aliases:
        if not principal.can_use_model(alias):
            continue
        resolved = config.redirected_model(alias)
        entry = config.model_mapping.get(resolved, {})
        target = entry.get("target", resolved)
        if (entry.get("enabled", True) and entry.get("provider") == provider_name
                and isinstance(target, str) and LIVE_MODELS.fullmatch(target)):
            models[alias] = target
    return models


def _default_model(config, models: Mapping[str, str]) -> str | None:
    default = _settings(config).get("default_model")
    if default is not None:
        if not isinstance(default, str) or not default.strip():
            raise LiveError(503, "live_configuration_error", "Invalid default Live model")
        return default if default in models else None
    return next(iter(models)) if len(models) == 1 else None


def _provider_key(config) -> str:
    provider = config.providers.get(_settings(config).get("provider", "openai_api"), {})
    if not provider or not provider.get("enabled", True):
        raise LiveError(503, "live_provider_unavailable", "The configured Live provider is disabled or missing")
    base_url = provider.get("base_url") or "https://api.openai.com/v1"
    try:
        origin = urlsplit(base_url)
        official = (
            origin.scheme == "https" and origin.netloc.lower() in {"api.openai.com", "api.openai.com:443"}
            and origin.path.rstrip("/") in {"", "/v1"} and not origin.query and not origin.fragment
        )
    except (TypeError, ValueError, AttributeError):
        official = False
    if not official:
        raise LiveError(503, "live_provider_unavailable", "Live requires the official OpenAI API provider")
    key = provider.get("api_key") or os.getenv(provider.get("api_key_env") or "", "")
    if not isinstance(key, str) or not key.strip() or "\r" in key or "\n" in key:
        raise LiveError(503, "live_provider_unavailable", "The configured Live provider has no usable API key")
    return key.strip()


def _route(config, principal: BridgePrincipal, model: str | None) -> LiveRoute:
    models = _live_models(config, principal)
    if model is None:
        model = _default_model(config, models)
        if model is None:
            raise LiveError(400, "live_model_required", "Choose an available Live model")
    try:
        require_model_access(principal, model)
    except BridgeAccessError:
        raise LiveError(403, "bridge_model_permission_error", "This Bridge key cannot use the requested model") from None
    target = models.get(model)
    if target is None:
        raise LiveError(404, "live_model_not_found", "The requested Live model is not enabled on the Bridge")
    return LiveRoute(target, _provider_key(config), model)


def _error_response(exc: LiveError) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else None
    return JSONResponse(build_error_response(str(exc), exc.code, exc.status), exc.status, headers=headers)


def _event_error(exc: LiveError, event: dict | None = None) -> dict:
    error = {"type": exc.code, "code": exc.code, "message": str(exc)}
    event_id = event.get("event_id") if event else None
    if isinstance(event_id, str) and len(event_id) <= 512:
        error["client_event_id"] = event_id
    return {"type": "error", "error": error}


def _upstream_error(event: dict) -> LiveError:
    error = event.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    # Avoid returning upstream messages that can include submitted input.
    if code in ("rate_limit_exceeded", "insufficient_quota"):
        return LiveError(429, "live_upstream_limited", "OpenAI Live rate or quota limit reached")
    if code in ("invalid_api_key", "permission_denied", "model_not_found"):
        return LiveError(502, "live_upstream_access_error", "OpenAI did not grant access to Live or the requested model")
    if code in ("content_filter", "content_policy_violation"):
        return LiveError(422, "live_content_rejected", "OpenAI Live rejected the content")
    if code in ("invalid_event", "invalid_request", "invalid_value", "invalid_type", "invalid_voice"):
        return LiveError(400, "live_upstream_rejected", "OpenAI Live rejected the session or command parameters")
    return LiveError(502, "live_upstream_rejected", "OpenAI Live reported a session error")


def _connection_error(exc: Exception) -> LiveError:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return LiveError(504, "live_timeout", "OpenAI Live did not respond before the deadline")
    if isinstance(exc, InvalidStatus):
        status = exc.response.status_code
        if status in (401, 403, 404):
            return LiveError(502, "live_upstream_access_error", "OpenAI did not grant access to Live")
        if status == 429:
            return LiveError(429, "live_upstream_limited", "OpenAI Live rate or quota limit reached")
    return LiveError(502, "live_connection_failed", "OpenAI Live connection failed or ended unexpectedly")


def _json_event(raw: str | bytes, *, upstream: bool = False) -> dict:
    try:
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_EVENT_BYTES:
            raise ValueError
        event = json.loads(raw)
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise ValueError
        return event
    except (ValueError, RecursionError):
        if upstream:
            raise LiveError(502, "live_protocol_error", "Invalid OpenAI Live event") from None
        raise LiveError(400, "live_invalid_event", "Expected a Live JSON text event") from None


async def _receive_event(upstream) -> dict:
    return _json_event(await upstream.recv(), upstream=True)


async def _send_event(upstream, event: dict) -> None:
    await upstream.send(json.dumps(event, ensure_ascii=True, separators=(",", ":")))


async def _race(*operations: Awaitable):
    tasks = [asyncio.create_task(operation) for operation in operations]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        return next(task for task in tasks if task in done).result()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _read_speech_request(request: Request) -> SpeechRequest:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_SPEECH_BODY:
            raise LiveError(413, "live_request_too_large", "Speech request is too large")
        body.extend(chunk)
    try:
        return SpeechRequest.model_validate_json(bytes(body))
    except ValidationError as exc:
        # Report the known field only. Validation diagnostics can include the input.
        names = {issue["loc"][0] for issue in exc.errors(include_input=False) if issue["loc"]}
        fields = ", ".join(sorted(names.intersection(SpeechRequest.model_fields)))
        message = f"Invalid speech parameters: {fields}" if fields else "Invalid speech request"
        raise LiveError(400, "live_invalid_speech_request", message) from None


def _speech_session(body: SpeechRequest, model: str) -> dict:
    instructions = (
        "Read the supplied script aloud immediately as a voiceover, once and in full. "
        "Do not add, translate, repeat, or paraphrase any words. After reading, remain silent."
    )
    if body.language:
        instructions += f" Spoken language: {body.language}."
    if body.instructions:
        instructions += f" Delivery and style: {body.instructions}"
    script = "Read this script exactly:\n" + body.input
    audio = {"format": {"type": "audio/pcm", "rate": body.sample_rate}}
    if body.voice is not None:
        voice = body.voice.model_dump() if isinstance(body.voice, CustomVoice) else body.voice
        audio["output"] = {"voice": voice}
    return {
        "model": model, "instructions": instructions, "audio": audio,
        "input": [{"type": "message", "role": "developer",
                   "content": [{"type": "input_text", "text": script}]}],
        "delegation": {"type": "client"},
    }


async def _send_silence(upstream, rate: int, closing: asyncio.Event) -> None:
    # The primary WebSocket inference loop expects a live input track.
    silence = base64.b64encode(bytes(rate // 5)).decode("ascii")
    while not closing.is_set():
        await _send_event(upstream, {"type": "session.input_audio.append", "audio": silence})
        await asyncio.sleep(0.1)
    await asyncio.Future()  # The receiver owns finalization and cancels this task.


class _SpeechAudio:
    def __init__(self, rate: int):
        self.limit = MAX_AUDIO_SECONDS * rate * 2
        self.pcm = bytearray()
        self.last_activity: float | None = None

    def append(self, encoded) -> None:
        try:
            chunk = base64.b64decode(encoded, validate=True)
            if len(chunk) % 2:
                raise ValueError
        except (TypeError, ValueError):
            raise LiveError(502, "live_protocol_error", "Invalid OpenAI Live PCM audio") from None
        if len(self.pcm) + len(chunk) > self.limit:
            raise LiveError(504, "live_audio_limit", "Live speech exceeded the duration limit")
        # Realtime transports may emit silence frames. Track audible content while
        # retaining all samples after the first audible frame, including the tail.
        audible = any(abs(sample) > 32 for (sample,) in struct.iter_unpack("<h", chunk))
        if audible:
            self.last_activity = asyncio.get_running_loop().time()
        if self.last_activity is not None:
            self.pcm.extend(chunk)


async def _capture_speech(upstream, audio: _SpeechAudio, closing: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    initial_deadline = loop.time() + FIRST_AUDIO_TIMEOUT
    closing_deadline = None
    while True:
        if closing_deadline is not None:
            deadline = closing_deadline
        elif audio.last_activity is None:
            deadline = initial_deadline
        else:
            deadline = audio.last_activity + TAIL_QUIET
        try:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            event = await asyncio.wait_for(_receive_event(upstream), remaining)
        except asyncio.TimeoutError:
            if closing_deadline is not None:
                raise LiveError(504, "live_finalize_timeout", "OpenAI Live did not confirm that speech ended") from None
            if audio.last_activity is None:
                raise LiveError(504, "live_no_audio", "OpenAI Live returned no audible speech") from None
            closing.set()
            await _send_event(upstream, {"type": "session.close"})
            closing_deadline = loop.time() + CLOSE_TIMEOUT
            continue
        kind = event["type"]
        if kind == "error":
            raise _upstream_error(event)
        if kind == "session.closed":
            reason = event.get("reason")
            if reason == "content":
                raise LiveError(422, "live_content_rejected", "OpenAI Live rejected the content")
            if closing_deadline is None or reason != "close_requested":
                raise LiveError(502, "live_incomplete_audio", "OpenAI Live ended before speech was finalized")
            return
        if kind == "session.output_audio.delta":
            audio.append(event.get("delta"))
        elif kind == "session.output_transcript.delta" and audio.last_activity is not None:
            audio.last_activity = loop.time()


async def _render_speech(route: LiveRoute, body: SpeechRequest) -> bytes:
    audio = _SpeechAudio(body.sample_rate)
    async with _connect_live(route) as upstream:
        await _send_event(upstream, {"type": "session.start", "session": _speech_session(body, route.model)})
        started = await asyncio.wait_for(_receive_event(upstream), START_TIMEOUT)
        if started["type"] == "error":
            raise _upstream_error(started)
        if started["type"] != "session.started":
            raise LiveError(502, "live_protocol_error", "OpenAI Live did not acknowledge startup")
        closing = asyncio.Event()
        await _race(_capture_speech(upstream, audio, closing), _send_silence(upstream, body.sample_rate, closing))
    return bytes(audio.pcm)


async def _wait_for_http_disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


def _wave_bytes(pcm: bytes, rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        stream.writeframes(pcm)
    return buffer.getvalue()


def _native_session(event: dict, config, principal: BridgePrincipal) -> LiveRoute:
    session = event.get("session")
    if event["type"] != "session.start" or not isinstance(session, dict):
        raise LiveError(400, "live_start_required", "Send session.start as the first Live event")
    model = session.get("model")
    if "model" in session and (not isinstance(model, str) or not model.strip() or len(model) > 200):
        raise LiveError(400, "live_invalid_model", "Expected a nonempty Live model alias")
    if (session.get("delegation", {"type": "client"}) != {"type": "client"}
            or session.get("triggers") not in (None, [])
            or session.get("store") not in (None, False)):
        raise LiveError(403, "live_unsupported_session", "Bridge Live supports client delegation without triggers or storage")
    route = _route(config, principal, model.strip() if model is not None else None)
    session["model"] = route.model
    session["delegation"] = {"type": "client"}
    return route


_NATIVE_COMMANDS = {
    "session.input_audio.append", "session.input_audio.mute", "session.input_audio.unmute",
    "session.output_audio.fixture.play", "session.instructions.append", "session.thinking.append",
    "session.commentary.append", "session.close",
}


def _native_command(event: dict) -> None:
    if event["type"] not in _NATIVE_COMMANDS:
        raise LiveError(403, "live_unsupported_event", "This command is unavailable with Bridge client delegation")


async def _read_native_event(websocket: WebSocket) -> dict:
    message = await websocket.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message["code"])
    return _json_event(message.get("text"))


async def _relay_native(websocket: WebSocket, route: LiveRoute, startup: dict) -> None:
    pending: asyncio.Queue[dict] = asyncio.Queue(maxsize=8)
    closing = asyncio.Event()

    async def read_client() -> None:
        while True:
            try:
                event = await _read_native_event(websocket)
                _native_command(event)
                pending.put_nowait(event)
            except asyncio.QueueFull:
                raise LiveError(429, "live_client_backpressure", "Too many pending Live commands") from None

    async def connect_and_relay() -> None:
        async with _connect_live(route) as upstream:
            await _send_event(upstream, startup)
            started = await asyncio.wait_for(_receive_event(upstream), START_TIMEOUT)
            if started["type"] == "error":
                raise _upstream_error(started)
            if started["type"] != "session.started":
                raise LiveError(502, "live_protocol_error", "OpenAI Live did not acknowledge startup")
            await websocket.send_json(started)

            async def send_commands() -> None:
                while True:
                    event = await pending.get()
                    await _send_event(upstream, event)
                    if event["type"] == "session.close":
                        closing.set()
                        await asyncio.sleep(CLOSE_TIMEOUT)
                        raise LiveError(504, "live_finalize_timeout", "OpenAI Live did not confirm closure")

            async def receive_events() -> None:
                while True:
                    event = await _receive_event(upstream)
                    if event["type"] == "error":
                        correlation = event.get("error")
                        correlation = correlation.get("client_event_id") if isinstance(correlation, dict) else None
                        await websocket.send_json(_event_error(_upstream_error(event), {"event_id": correlation}))
                        if closing.is_set():
                            return
                    else:
                        await websocket.send_json(event)
                        if event["type"] == "session.closed":
                            return

            await _race(receive_events(), send_commands())

    await _race(read_client(), connect_and_relay())


def create_live_router(get_config: Callable, record_request: Callable | None = None) -> APIRouter:
    router = APIRouter()

    @router.get("/v1/live/capabilities")
    async def capabilities(request: Request):
        try:
            config = get_config()
            principal = _principal(request.headers, config)
            models = _live_models(config, principal)
            if models:
                _provider_key(config)
            return {
                "models": [{"id": alias, "upstream_model": target} for alias, target in models.items()],
                "default_model": _default_model(config, models),
                "voices": VOICE_NAMES,
                "default_voice": DEFAULT_VOICE,
                "custom_voices": True,
                "websocket_audio_formats": LIVE_FORMATS,
                "speech_response_formats": ["wav", "pcm"],
                "speech_sample_rates": SPEECH_RATES,
            }
        except LiveError as exc:
            return _error_response(exc)

    @router.post("/v1/audio/speech", responses={
        200: {"content": {"audio/wav": {}, "application/octet-stream": {}}},
    })
    async def speech(request: Request):
        started = time.time()
        status, error = 500, "internal_error"
        model, target_model, provider, voice = "unknown", "", "", None
        duration = None
        try:
            config = get_config()
            principal = _principal(request.headers, config)
            body = await _read_speech_request(request)
            # Only log recognized metadata. Never include input, instructions or PCM.
            if body.model in config.model_mapping or body.model in config.data.get("model_redirects", {}):
                model = body.model
            if isinstance(body.voice, CustomVoice):
                voice = body.voice.id if re.fullmatch(r"voice_[A-Za-z0-9_-]+", body.voice.id) else "custom"
            elif body.voice is None or body.voice in VOICE_NAMES:
                voice = body.voice or DEFAULT_VOICE
            route = _route(config, principal, body.model)
            model, target_model = route.alias, route.model
            provider = _settings(config).get("provider", "openai_api")
            pcm = await asyncio.wait_for(
                _race(_wait_for_http_disconnect(request), _render_speech(route, body)),
                SPEECH_TIMEOUT,
            )
            if pcm is None:
                status, error = 499, "client_disconnected"
                return Response(status_code=499)
            headers = {"Cache-Control": "no-store"}
            if body.response_format == "pcm":
                headers["X-Audio-Sample-Rate"] = str(body.sample_rate)
                response = Response(pcm, media_type="application/octet-stream", headers=headers)
            else:
                response = Response(_wave_bytes(pcm, body.sample_rate), media_type="audio/wav", headers=headers)
            duration = round(len(pcm) / (2 * body.sample_rate), 3)
            status, error = response.status_code, ""
            return response
        except ClientDisconnect:
            status, error = 499, "client_disconnected"
            return Response(status_code=499)
        except asyncio.CancelledError:
            status, error = 499, "client_disconnected"
            raise
        except LiveError as exc:
            status, error = exc.status, exc.code
            return _error_response(exc)
        except (OSError, TimeoutError, WebSocketException, ValueError) as exc:
            failure = _connection_error(exc)
            status, error = failure.status, failure.code
            return _error_response(failure)
        finally:
            if record_request is not None:
                record_request(
                    started, model, "audio/speech", status, False, error,
                    provider=provider, target_model=target_model, upstream_api="live",
                    details={"voice": voice, "audio_duration_seconds": duration},
                )

    @router.websocket("/v1/live/sessions")
    async def session(websocket: WebSocket):
        try:
            _principal(websocket.headers, get_config())
        except LiveError as exc:
            if "websocket.http.response" in websocket.scope.get("extensions", {}):
                await websocket.send_denial_response(_error_response(exc))
            else:
                await websocket.close(code=1008)
            return
        await websocket.accept()
        startup = None
        try:
            startup = await asyncio.wait_for(_read_native_event(websocket), START_TIMEOUT)
            config = get_config()
            if websocket.query_params:
                raise LiveError(400, "live_invalid_query", "Set Live parameters in session.start")
            route = _native_session(startup, config, _principal(websocket.headers, config))
            await _relay_native(websocket, route, startup)
            await websocket.close()
        except WebSocketDisconnect:
            return
        except (LiveError, OSError, TimeoutError, WebSocketException, ValueError) as exc:
            error = exc if isinstance(exc, LiveError) else _connection_error(exc)
            try:
                await websocket.send_json(_event_error(error, startup))
                await websocket.close(code=1008 if error.status < 500 else 1011)
            except (WebSocketDisconnect, OSError):
                pass

    return router
