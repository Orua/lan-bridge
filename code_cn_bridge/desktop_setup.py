"""One-time setup for a clean, local, desktop-owned bridge."""

from pathlib import Path

from .access_control import access_control_enabled, enabled_access_keys_exist, get_access_key_store
from .codex_auth import NativeAuthError, native_auth_settings, read_native_credentials, resolve_auth_file
from .config import Config


def setup_desktop(cfg: Config, *, signed_in: bool = False) -> dict[str, str]:
    home = Path.home()
    private_login = home / ".lan-bridge" / "codex" / "auth.json"
    server = cfg.data["server"]
    auth = native_auth_settings(cfg)
    existing = {"state": "existing"}
    if (
        cfg.config_path != home / ".lan-bridge.yaml"
        or cfg.server_host != "127.0.0.1"
        or server.get("host", "127.0.0.1") != "127.0.0.1"
        or server.get("native_codex_base_url")
        or not access_control_enabled(cfg)
        or cfg.data["access_control"].get("store_path")
    ):
        return existing

    store = get_access_key_store(cfg)
    fresh = not cfg.config_path.exists() and not store.path.exists()
    if not fresh and not (
        server.get("desktop_setup") is True
        and auth.get("enabled") is True
        and auth.get("auth_file", "") in ("", str(private_login))
        and enabled_access_keys_exist(cfg)
    ):
        return existing

    # A manual browser sign-in uses a separate CODEX_HOME. Never overwrite,
    # copy or log the credentials that Codex itself is already using.
    selected = private_login if signed_in else resolve_auth_file(cfg)
    try:
        read_native_credentials(selected)
    except NativeAuthError:
        return {"state": "login_required"}

    if not fresh:
        if not signed_in:
            return existing
        if auth.get("auth_file") != str(private_login):
            with cfg.edit() as data:
                data["server"]["native_auth_injection"]["auth_file"] = str(private_login)
        return {"state": "ready"}

    with store.first_desktop_key() as key:
        with cfg.edit() as data:
            data["server"].update({
                "host": "127.0.0.1",
                "port": cfg.server_port,
                "auto_start": True,
                "desktop_setup": True,
                "native_auth_injection": {
                    "enabled": True,
                    "auth_file": str(private_login) if signed_in else "",
                },
            })
    return {"state": "ready", "key": key}
