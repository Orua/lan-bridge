import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from code_cn_bridge import native_proxy, server
from code_cn_bridge.config import Config
from code_cn_bridge.native_pool import NativeClientPool, NativeKeyBusy, native_capacity_settings
from code_cn_bridge.protocol_adapters import convert_chat_request_to_responses, convert_responses_response_to_chat


def request():
    return Request({"type": "http", "method": "POST", "path": "/v1/responses", "headers": []})


def test_ten_concurrent_requests_obey_key_limit_and_release_all_leases():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        count = 0
        async def upstream(req):
            nonlocal count
            count += 1
            if count == 2:
                entered.set()
            await release.wait()
            return httpx.Response(200, json={"id": "resp_limit", "output": []})
        cfg = SimpleNamespace(data={"server": {"native_per_key_max_active": 2}})
        cfg._native_http_pool = NativeClientPool(max_active=2, max_waiters=4)
        with patch("code_cn_bridge.native_pool.make_native_async_client", side_effect=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(upstream))), patch.object(native_proxy, "native_request_headers", return_value={}):
            tasks = [asyncio.create_task(native_proxy.proxy_native_responses(request(), {"input": [], "stream": False}, "test", cfg, access_key_id="key-a")) for _ in range(10)]
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.sleep(0)
            assert count == 2
            release.set()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            assert sum(isinstance(r, NativeKeyBusy) for r in results) == 8
            assert cfg._native_http_pool.snapshot()["reserved"] == cfg._native_http_pool.snapshot()["active"] == 0
            rec = cfg._native_key_limiter.snapshot()["key-a"]
            assert rec["requests"] == rec["peak_active"] == 2 and rec["rejected"] == 8 and rec["active"] == 0
        await cfg._native_http_pool.close()
    asyncio.run(run())


def test_native_pool_cancel_releases_lease():
    async def run():
        entered = asyncio.Event()
        async def upstream(req):
            entered.set()
            await asyncio.Event().wait()
        cfg = SimpleNamespace(data={"server": {}})
        cfg._native_http_pool = NativeClientPool(max_active=1)
        with patch("code_cn_bridge.native_pool.make_native_async_client", side_effect=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(upstream))), patch.object(native_proxy, "native_request_headers", return_value={}):
            task = asyncio.create_task(native_proxy.proxy_native_responses(request(), {"input": []}, "test", cfg, access_key_id="key-a"))
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert cfg._native_http_pool.snapshot()["reserved"] == cfg._native_http_pool.snapshot()["active"] == 0
            assert cfg._native_key_limiter.snapshot()["key-a"]["active"] == 0
        await cfg._native_http_pool.close()
    asyncio.run(run())


def test_personal_preset_is_opt_in_and_key_rate_limit_is_independent():
    from code_cn_bridge.native_pool import NativeKeyLimiter
    assert native_capacity_settings(SimpleNamespace(data={"server": {}}))["max_active"] == 32
    cfg = SimpleNamespace(data={"server": {"native_usage_preset": "personal", "native_per_key_requests_per_minute": 1}})
    settings = native_capacity_settings(cfg)
    assert settings["max_active"] == 2 and settings["max_waiters"] == 4
    limiter = NativeKeyLimiter()
    rec = limiter.acquire("key-a", settings)
    rec["active"] -= 1
    with pytest.raises(NativeKeyBusy) as caught:
        limiter.acquire("key-a", settings)
    assert 1 <= caught.value.retry_after <= 61
    limiter.acquire("key-b", settings)


def test_previous_response_cache_is_isolated_per_bridge_key():
    native_proxy._native_context_put("resp_isolation_v1", [{"role": "user", "content": "private-a"}], [], access_key_id="key-a")
    with pytest.raises(native_proxy.ResponseContextAccessError):
        native_proxy._prepare_native_responses_payload({"previous_response_id": "resp_isolation_v1", "input": []}, "test", "key-b")
    result = native_proxy._prepare_native_responses_payload({"previous_response_id": "resp_isolation_v1", "input": "next"}, "test", "key-a")
    assert result["input"][0]["content"] == "private-a" and result["input"][1]["content"][0]["text"] == "next"


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503, 302])
def test_upstream_status_retry_after_and_redirect_safety(status):
    async def run():
        seen = []
        def upstream(req):
            seen.append(req.url.host)
            return httpx.Response(status, content=b"private echoed prompt", headers={"retry-after": "7", "location": "https://evil.invalid/steal"})
        cfg = SimpleNamespace(data={"server": {}})
        client = httpx.AsyncClient(transport=httpx.MockTransport(upstream), follow_redirects=False)
        with patch.object(native_proxy, "_native_client", return_value=client), patch.object(native_proxy, "native_request_headers", return_value={"authorization": "Bearer test-only"}):
            with pytest.raises(native_proxy.NativeUpstreamHTTPError) as caught:
                await native_proxy.proxy_native_responses(request(), {"input": []}, "test", cfg)
            assert caught.value.status_code == status and caught.value.headers["retry-after"] == "7"
            assert "private" not in str(caught.value) and seen == ["chatgpt.com"]
            assert client.is_closed
    asyncio.run(run())


def test_native_client_always_verifies_tls_and_disables_redirects():
    from code_cn_bridge.http_utils import make_native_async_client
    with patch("code_cn_bridge.http_utils.httpx.AsyncClient") as factory:
        make_native_async_client(verify=False, follow_redirects=True)
    assert factory.call_args.kwargs["verify"] is not False
    assert factory.call_args.kwargs["follow_redirects"] is False


def test_http_websocket_and_chat_adapter_preserve_tool_ids_and_utf8(tmp_path):
    cfg = Config(tmp_path / "absent.yaml")
    cfg.data["access_control"]["enabled"] = False
    call = {"type": "function_call", "id": "fc_real", "call_id": "call-real", "name": "probe", "arguments": "{}"}
    final = {"id": "resp-equivalent", "status": "completed", "model": "gpt-6-astra", "output": [call]}
    events = [{"type": "response.created", "response": {"id": final["id"]}}, {"type": "response.output_item.done", "output_index": 0, "item": call}, {"type": "response.output_text.delta", "delta": "中文"}, {"type": "response.completed", "response": final}]
    raw = b"".join(("data: " + json.dumps(e, ensure_ascii=False) + "\r\n\r\n").encode() for e in events).rstrip(b"\r\n")
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for byte in raw:
                yield bytes([byte])
    def upstream(req):
        return httpx.Response(200, stream=Stream(), headers={"content-type": "text/event-stream"})
    with patch.object(server, "get_config", return_value=cfg), patch("code_cn_bridge.config.get_config", return_value=cfg), patch.object(native_proxy, "native_request_headers", return_value={}), patch.object(native_proxy, "_native_client", side_effect=lambda *a: httpx.AsyncClient(transport=httpx.MockTransport(upstream))):
        client = TestClient(server.create_app())
        http = client.post("/v1/responses", json={"model": "gpt-6-astra", "input": [], "stream": True})
        assert http.content == raw
        with client.websocket_connect("/v1/responses") as ws:
            ws.send_json({"type": "response.create", "model": "gpt-6-astra", "input": []})
            received = [ws.receive_json() for _ in events]
        assert received == events
    chat = convert_responses_response_to_chat(final, "test")
    assert chat["choices"][0]["message"]["tool_calls"][0]["id"] == "call-real"
    restored = convert_chat_request_to_responses({"model": "test", "messages": [chat["choices"][0]["message"], {"role": "tool", "tool_call_id": "call-real", "content": "result"}]}, "test")
    assert restored["input"][0]["call_id"] == restored["input"][1]["call_id"] == "call-real"


def test_websocket_disconnect_cancels_upstream_without_waiting_for_next_chunk(tmp_path):
    cfg = Config(tmp_path / "absent.yaml")
    cfg.data["access_control"]["enabled"] = False
    entered, closed = threading.Event(), threading.Event()
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.Event().wait()
            yield b"unreachable"
        async def aclose(self):
            closed.set()
    with patch.object(server, "get_config", return_value=cfg), patch("code_cn_bridge.config.get_config", return_value=cfg), patch.object(native_proxy, "native_request_headers", return_value={}), patch.object(native_proxy, "_native_client", side_effect=lambda *a: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=Stream(), headers={"content-type": "text/event-stream"})))):
        client = TestClient(server.create_app())
        with client.websocket_connect("/v1/responses") as ws:
            ws.send_json({"type": "response.create", "model": "gpt-6-astra", "input": []})
            assert entered.wait(2)
        assert closed.wait(2)
    assert cfg._native_key_limiter.snapshot()[""]["active"] == 0


def test_connect_retry_keeps_request_identity_and_never_replays_after_write():
    from code_cn_bridge.http_utils import send_with_connect_retries
    async def run(after_write):
        identities = []
        class Client:
            async def send(self, req, **kwargs):
                identities.append(req.headers["x-client-request-id"])
                if after_write:
                    await req.extensions["trace"]("http11.send_request_headers.started", {})
                if len(identities) == 1:
                    raise httpx.ConnectError("test", request=req)
                return httpx.Response(200)
        req = httpx.Request("POST", "https://chatgpt.com/backend-api/codex/responses", headers=native_proxy.native_request_headers({}), json={})
        with patch("code_cn_bridge.http_utils.anyio.sleep", new_callable=AsyncMock):
            if after_write:
                with pytest.raises(httpx.ConnectError):
                    await send_with_connect_retries(Client(), req)
                assert len(identities) == 1
            else:
                await send_with_connect_retries(Client(), req)
                assert len(identities) == 2 and len(set(identities)) == 1
    asyncio.run(run(False))
    asyncio.run(run(True))


@pytest.mark.parametrize("endpoint", ["/v1/responses", "/v1/chat/completions"])
def test_api_key_provider_error_path_keeps_existing_status(tmp_path, endpoint):
    from code_cn_bridge.provider_proxy import ProviderResponsesHTTPError, ChatToResponsesHTTPError
    cfg = Config(tmp_path / "absent.yaml")
    cfg.data["access_control"]["enabled"] = False
    cfg.data["providers"]["fixture"] = {"adapter": "openai", "base_url": "https://mock.invalid/v1", "api_key": "fake-only", "wire_api": "responses"}
    cfg.data["model_mapping"]["fixture-model"] = {"provider": "fixture", "target": "fixture-upstream", "inbound_protocol": "chat_completions", "upstream_protocol": "responses"}
    body = {"model": "fixture-model", "stream": False}
    body.update({"input": []} if endpoint.endswith("responses") else {"messages": [{"role": "user", "content": "hello"}]})
    with patch.object(server, "get_config", return_value=cfg), patch("code_cn_bridge.config.get_config", return_value=cfg), patch.object(server, "proxy_provider_responses", side_effect=ProviderResponsesHTTPError("fixture", 429, b"limited")), patch.object(server, "proxy_chat_to_responses", side_effect=ChatToResponsesHTTPError("fixture", 429, b"limited")):
        response = TestClient(server.create_app()).post(endpoint, json=body)
    assert response.status_code == 429
