import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from code_cn_bridge import server
from code_cn_bridge.access_control import AccessKeyStore
from code_cn_bridge.config import Config
from code_cn_bridge.native_proxy import native_request_headers
from code_cn_bridge.codex_auth import NativeAuthError


def config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("server:\n  native_auth_injection:\n    enabled: true\naccess_control:\n  enabled: false\n  store_path: " + str(tmp_path / "keys.json").replace("\\", "/"), encoding="utf-8")
    return Config(path)


def test_native_injection_requires_access_control_even_after_hot_reload(tmp_path):
    cfg = config(tmp_path)
    with patch.object(server, "get_config", return_value=cfg), patch("code_cn_bridge.config.get_config", return_value=cfg), patch.object(server, "proxy_native_responses", new_callable=AsyncMock) as upstream:
        client = TestClient(server.create_app())
        for enable in (False, True, False):
            cfg._config_path.write_text(cfg._config_path.read_text().replace("enabled: false", "enabled: true") if enable else cfg._config_path.read_text().replace("access_control:\n  enabled: true", "access_control:\n  enabled: false"))
            cfg.reload()
            response = client.post("/v1/responses", json={"model": "gpt-test", "input": "private"})
            assert response.status_code == 503
            assert response.json()["error"]["type"] == "bridge_configuration_error"
        upstream.assert_not_called()


@pytest.mark.parametrize("url", ["http://chatgpt.com/backend-api/codex", "https://chatgpt.com.evil.invalid/backend-api/codex", "https://user:pass@chatgpt.com/backend-api/codex", "https://chatgpt.com:8443/backend-api/codex", "https://chatgpt.com/elsewhere", "https://api.openai.com/backend-api/codex", "https://chatgpt.com/backend-api/codex?target=evil", "https://chatgpt.com/backend-api/codex#fragment"])
def test_native_injection_rejects_non_https_upstream(tmp_path, url):
    cfg = config(tmp_path)
    cfg.data["access_control"]["enabled"] = True
    AccessKeyStore(tmp_path / "keys.json").create("test", ["*"])
    cfg.data["server"]["native_codex_base_url"] = url
    with patch("code_cn_bridge.native_proxy.load_native_credentials") as credentials:
        with pytest.raises(NativeAuthError):
            native_request_headers({}, cfg)
        credentials.assert_not_called()


def test_workbuddy_request_capture_is_metadata_only_by_default(tmp_path):
    cfg = SimpleNamespace(_data={"server": {"audit_log_path": str(tmp_path / "audit.jsonl")}})
    raw = b'{"model":"test","input":"PRIVATE-PROMPT sk-fake-private-key def private_code(): pass"}'
    req = Request({"type": "http", "method": "POST", "path": "/v1/responses", "headers": [(b"user-agent", b"WorkBuddy"), (b"authorization", b"Bearer private-header")], "query_string": b""})
    with patch.object(server, "get_config", return_value=cfg):
        path = server._write_workbuddy_received_capture("responses", "safe-id", req, raw, "")
        server._write_debug_body_snapshot("responses", "safe-id", raw, "test")
        server._audit_event("test", "safe-id", raw_preview=server._body_preview(raw), probe=server._invalid_json_probe(raw), prompt_preview=raw.decode())
        content = "\n".join(p.read_text() for p in tmp_path.rglob("*") if p.is_file())
    assert path
    assert "PRIVATE-PROMPT" not in content and "sk-fake-private-key" not in content and "private_code" not in content
    assert "private-header" not in content
    assert json.loads(open(path, encoding="utf-8").read())["raw_bytes"] == len(raw)


def test_yaml_import_cannot_disable_native_authentication(tmp_path):
    from code_cn_bridge import admin_api
    from fastapi import HTTPException
    cfg = config(tmp_path)
    cfg.data["access_control"]["enabled"] = True
    AccessKeyStore(tmp_path / "keys.json").create("test", ["*"])
    cfg.save()
    before = cfg._config_path.read_bytes()
    with patch.object(admin_api, "get_config", return_value=cfg):
        with pytest.raises(HTTPException) as caught:
            asyncio.run(admin_api.import_config({"yaml": "access_control:\n  enabled: false"}))
    assert caught.value.status_code == 503
    assert cfg.data["access_control"]["enabled"] is True and cfg._config_path.read_bytes() == before


def test_explicit_capture_has_size_expiry_rotation_and_credential_redaction(tmp_path):
    import time
    from code_cn_bridge.privacy import diagnostic_policy, prune_diagnostic_captures
    cfg = SimpleNamespace(_data={"server": {"audit_log_path": str(tmp_path / "audit.jsonl"), "diagnostics": {"capture_content": True, "capture_until": time.time() + 60, "max_body_bytes": 100}}})
    with patch.object(server, "get_config", return_value=cfg):
        for i in range(12):
            path = server._write_debug_body_snapshot("responses", str(i), b'{"api_key":"sk-fake-secret","input":"' + b"private" * 100 + b'"}', "test")
        files = list((tmp_path / "lan-bridge-debug-bodies").glob("*.json"))
        assert len(files) <= 10
        payload = json.loads(open(path, encoding="utf-8").read())
        assert payload["truncated"] is True and "sk-fake-secret" not in payload["body_text_redacted"]
        # A legacy file is not ours to delete.
        legacy = tmp_path / "lan-bridge-debug-bodies" / "old-user-file.txt"
        legacy.write_text("legacy", encoding="utf-8")
        for file in files:
            data = json.loads(file.read_text())
            data["expires_at"] = time.time() - 1
            file.write_text(json.dumps(data))
        prune_diagnostic_captures(legacy.parent)
        assert legacy.exists() and not list(legacy.parent.glob("private-v1-*.json"))
        cfg._data["server"]["diagnostics"]["capture_until"] = time.time() + 7200
        assert not diagnostic_policy(cfg)["content_capture_active"]
