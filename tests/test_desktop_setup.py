import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from code_cn_bridge import admin_api, server
from code_cn_bridge.access_control import (
    BridgeAccessError, authenticate_bridge_headers, get_access_key_store,
)
from code_cn_bridge.codex_auth import load_native_credentials, native_auth_injection_enabled
from code_cn_bridge.config import Config
from code_cn_bridge.desktop_setup import setup_desktop


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "user-codex"))
    cfg = Config(tmp_path / ".lan-bridge.yaml")
    monkeypatch.setattr(admin_api, "get_config", lambda: cfg)
    monkeypatch.setattr(server, "get_config", lambda: cfg)
    return cfg


def write_login(home):
    home.mkdir(parents=True, exist_ok=True)
    path = home / "auth.json"
    path.write_text(json.dumps({"tokens": {
        "access_token": "fixture-access", "account_id": "fixture-account",
    }}), encoding="utf-8")
    return path


def test_desktop_once_only_and_no_credentials_in_config(desktop, tmp_path):
    auth = write_login(tmp_path / "user-codex")
    before = auth.read_bytes()
    result = setup_desktop(desktop)
    assert result["state"] == "ready"
    key = result["key"]
    store = get_access_key_store(desktop)
    saved = desktop.config_path.read_text(encoding="utf-8") + store.path.read_text(encoding="utf-8")
    assert all(value not in saved for value in (key, "fixture-access", "fixture-account"))
    assert auth.read_bytes() == before
    assert not (auth.parent / "config.toml").exists()
    restarted = Config(desktop.config_path)
    assert restarted.server_host == "127.0.0.1" and restarted.server_port == 8765
    assert restarted.data["server"]["auto_start"] is True
    assert native_auth_injection_enabled(restarted)
    assert authenticate_bridge_headers({"authorization": f"Bearer {key}"}, restarted).key_id
    with pytest.raises(BridgeAccessError):
        authenticate_bridge_headers({}, restarted)
    assert setup_desktop(restarted) == {"state": "existing"}
    assert len(store.list_records()) == 1


@pytest.mark.parametrize("content", [None, "{", '{"tokens":{}}',
    '{"tokens":{"account_id":"fixture","access_token":"x.eyJleHAiOjF9.x"}}'])
def test_no_usable_login_and_private_login_recovery(desktop, tmp_path, content):
    user = tmp_path / "user-codex" / "auth.json"
    if content is not None:
        user.parent.mkdir()
        user.write_text(content, encoding="utf-8")
    assert setup_desktop(desktop) == {"state": "login_required"}
    assert not desktop.config_path.exists()
    assert not get_access_key_store(desktop).path.exists()
    private = write_login(tmp_path / ".lan-bridge" / "codex")
    result = setup_desktop(desktop, signed_in=True)
    assert result["state"] == "ready"
    assert load_native_credentials(desktop).account_id == "fixture-account"
    private.write_text("{}", encoding="utf-8")
    assert setup_desktop(desktop) == {"state": "login_required"}
    write_login(private.parent)
    assert setup_desktop(desktop, signed_in=True) == {"state": "ready"}
    assert authenticate_bridge_headers({"authorization": "Bearer " + result["key"]}, desktop).key_id
    assert (user.read_text(encoding="utf-8") if user.exists() else None) == content


@pytest.mark.parametrize("existing", ["yaml", "keys", "revoked", "lan", "custom", "disabled"])
def test_never_replace_user_configuration(desktop, tmp_path, existing):
    write_login(tmp_path / "user-codex")
    store = get_access_key_store(desktop)
    if existing == "yaml":
        desktop.config_path.write_text("# user's config\n", encoding="utf-8")
    elif existing in ("keys", "revoked"):
        _, record = store.create("mine", ["*"])
        if existing == "revoked":
            store.revoke(record["id"])
    elif existing == "lan":
        desktop.set_runtime_server_address("0.0.0.0", 8765)
    elif existing == "custom":
        desktop = Config(tmp_path / "custom.yaml")
    else:
        desktop.data["access_control"]["enabled"] = False
    def snapshot():
        return [p.read_bytes() if p.exists() else None for p in (desktop.config_path, store.path)]
    before = snapshot()
    assert setup_desktop(desktop) == {"state": "existing"}
    assert snapshot() == before
    assert not native_auth_injection_enabled(desktop)


def test_failed_save_rolls_back_new_verifier_and_can_retry(desktop, tmp_path, monkeypatch):
    write_login(tmp_path / "user-codex")
    def fail():
        raise OSError("read-only")
    with monkeypatch.context() as patch:
        patch.setattr(desktop, "save", fail)
        with pytest.raises(OSError):
            setup_desktop(desktop)
    assert not native_auth_injection_enabled(desktop)
    assert not get_access_key_store(desktop).path.exists()
    assert setup_desktop(desktop)["state"] == "ready"


def test_local_desktop_session_required(desktop, tmp_path, monkeypatch):
    write_login(tmp_path / "user-codex")
    endpoint = "/admin/api/desktop-setup"
    headers = {"x-bridge-desktop": "test-session"}
    monkeypatch.setenv("LAN_BRIDGE_DESKTOP_SESSION", "test-session")
    app = server.create_app()
    peer = TestClient(app, client=("192.168.2.3", 8080))
    assert peer.post(endpoint, headers=headers).status_code == 403
    client = TestClient(app, client=("127.0.0.1", 8080))
    assert client.post(endpoint).status_code == 403
    assert not desktop.config_path.exists()
    response = client.post(endpoint, headers=headers)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) == {"state", "key"}
    assert client.post(endpoint, headers=headers).json() == {"state": "existing"}
