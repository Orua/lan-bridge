import asyncio
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from code_cn_bridge import admin_api, server
from code_cn_bridge.config import Config
from code_cn_bridge.routing import resolve_route
from code_cn_bridge.access_control import ANONYMOUS_PRINCIPAL
from code_cn_bridge.adapters.openai import OpenAICompatibleAdapter


@pytest.fixture
def cfg(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "native_models": {"gpt-6.1-sol": {"enabled": True}},
        "providers": {"api": {"adapter": "openai", "api_key": "test-only"}},
        "model_mapping": {"gpt-6.1-sol-api": {
            "provider": "api", "target": "upstream-sol", "enabled": True,
            "wire_api": "responses", "use_proxy": True,
            "proxy_url": "http://127.0.0.1:9999",
        }},
        "model_redirects": {"gpt-6.1-sol": "gpt-6.1-sol-api"},
    }), encoding="utf-8")
    return Config(path)


def test_redirect_uses_target_route_and_retains_requested_name(cfg):
    route = resolve_route(cfg, "gpt-6.1-sol")
    assert (route.kind, route.provider, route.target_model) == ("custom", "api", "upstream-sol")
    assert route.requested_model == "gpt-6.1-sol"
    assert route.metadata["wire_api"] == "responses"
    assert cfg.resolve_model("gpt-6.1-sol") == ("api", "upstream-sol")
    assert server._effective_model_entry(cfg, "gpt-6.1-sol") == cfg.model_mapping["gpt-6.1-sol-api"]
    assert server._model_proxy_url(cfg, alias="gpt-6.1-sol") == "http://127.0.0.1:9999"


def test_redirect_to_native_and_cycle_fail_closed(cfg):
    cfg.data["model_redirects"] = {"gpt-6.1-sol-api": "gpt-6.1-sol"}
    assert resolve_route(cfg, "gpt-6.1-sol-api").kind == "native_codex"
    cfg.data["model_redirects"]["gpt-6.1-sol"] = "gpt-6.1-sol-api"
    assert resolve_route(cfg, "gpt-6.1-sol").provider == "unknown"


def test_disabled_or_deleted_target_does_not_fall_back_native(cfg):
    cfg.model_mapping["gpt-6.1-sol-api"]["enabled"] = False
    assert resolve_route(cfg, "gpt-6.1-sol").provider == "unknown"
    del cfg.model_mapping["gpt-6.1-sol-api"]
    assert resolve_route(cfg, "gpt-6.1-sol").provider == "unknown"


def test_save_clear_persistence_and_cycle_rollback(cfg):
    catalog = {"models": [
        {"alias": "gpt-6.1-sol", "enabled": True, "read_only": True},
        {"alias": "gpt-6.1-sol-api", "enabled": True, "read_only": False},
    ]}
    with patch.object(admin_api, "get_config", return_value=cfg), patch.object(
        admin_api, "list_models", new=AsyncMock(return_value=catalog)
    ):
        with pytest.raises(HTTPException, match="循环"):
            asyncio.run(admin_api.update_model_redirect("gpt-6.1-sol-api", {"redirect_to": "gpt-6.1-sol"}, None))
        assert "gpt-6.1-sol-api" not in cfg.data["model_redirects"]
        asyncio.run(admin_api.update_model_redirect("gpt-6.1-sol", {"redirect_to": ""}, None))
        assert resolve_route(cfg, "gpt-6.1-sol").kind == "native_codex"
        asyncio.run(admin_api.update_model_redirect("gpt-6.1-sol", {"redirect_to": "gpt-6.1-sol-api"}, None))
        assert Config(cfg.config_path).redirected_model("gpt-6.1-sol") == "gpt-6.1-sol-api"


@pytest.mark.parametrize("endpoint", ["chat/completions", "responses"])
@pytest.mark.parametrize("stream", [False, True])
def test_http_redirect_records_original_and_actual_model(cfg, endpoint, stream):
    cfg.data["server"]["audit_enabled"] = False
    cfg.model_mapping["gpt-6.1-sol-api"]["inbound_protocol"] = "chat_completions"
    proxy_name = "proxy_chat_to_responses" if endpoint == "chat/completions" else "proxy_provider_responses"
    body = {"model": "gpt-6.1-sol", "stream": stream}
    body.update({"messages": [{"role": "user", "content": "hello"}]} if endpoint == "chat/completions" else {"input": "hello"})
    with (
        patch("code_cn_bridge.middleware.authenticate_bridge_headers", return_value=ANONYMOUS_PRINCIPAL),
        patch.object(server, "get_config", return_value=cfg),
        patch.object(server, "_resolve_adapter", return_value=(OpenAICompatibleAdapter(), "api", "upstream-sol", "test-only")),
        patch.object(server, proxy_name, new=AsyncMock(return_value=JSONResponse({"ok": True}))) as proxy,
        patch.object(server, "_record_request") as record,
    ):
        result = TestClient(server.create_app()).post(f"/v1/{endpoint}", json=body)
    assert result.status_code == 200
    proxy.assert_awaited_once()
    assert "upstream-sol" in proxy.await_args.args
    assert proxy.await_args.kwargs["proxy_url"] == "http://127.0.0.1:9999"
    assert record.call_args.args[1] == "gpt-6.1-sol"
    assert record.call_args.kwargs["target_model"] == "upstream-sol"


@pytest.mark.parametrize("endpoint", ["chat/completions", "responses", "responses/compact"])
def test_broken_redirect_is_rejected_before_any_fallback(cfg, endpoint):
    cfg.data["server"]["audit_enabled"] = False
    del cfg.model_mapping["gpt-6.1-sol-api"]
    body = {"model": "gpt-6.1-sol", "input": "hello"}
    if endpoint == "chat/completions":
        body = {"model": "gpt-6.1-sol", "messages": [{"role": "user", "content": "hello"}]}
    with (
        patch("code_cn_bridge.middleware.authenticate_bridge_headers", return_value=ANONYMOUS_PRINCIPAL),
        patch.object(server, "get_config", return_value=cfg),
        patch.object(server, "_record_request"),
    ):
        result = TestClient(server.create_app()).post(f"/v1/{endpoint}", json=body)
    assert result.status_code == 400
    assert "model_redirect_unavailable" in result.text

