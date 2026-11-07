import uuid
from unittest.mock import patch

import httpx
import pytest

from code_cn_bridge.native_proxy import native_request_headers, NativeMetadataError


def test_native_request_headers_never_forward_client_auth():
    headers = native_request_headers(httpx.Headers({
        "Authorization": "Bearer private", "chatgpt-account-id": "attacker",
        "x-oai-attestation": "ticket", "host": "evil.invalid", "cookie": "secret",
        "user-agent": "codex_cli_rs/fiction",
    }))
    assert not {"authorization", "chatgpt-account-id", "x-oai-attestation", "host", "cookie"} & headers.keys()
    assert headers["user-agent"].startswith("LAN-Bridge/")


def test_native_metadata_preserves_legitimate_values_without_synthesizing_identity():
    supplied = {"originator": "codex_cli_rs", "session_id": "real-session",
                "x-codex-installation-id": "real-install", "x-client-request-id": str(uuid.uuid4())}
    headers = native_request_headers(httpx.Headers(supplied))
    assert all(headers[k] == v for k, v in supplied.items())
    absent = native_request_headers({})
    assert not {"originator", "session_id", "session-id", "x-codex-installation-id"} & absent.keys()


@pytest.mark.parametrize("pairs", [
    [("session_id", "a"), ("session-id", "b")],
    [("session_id", "a"), ("session_id", "a")],
    [("originator", "bad\r\nInjected: yes")],
    [("x-client-request-id", "a b")],
    [("x-codex-window-id", "x" * 4097)],
])
def test_conflicting_session_headers_have_deterministic_handling(pairs):
    with pytest.raises(NativeMetadataError):
        native_request_headers(httpx.Headers(pairs))


def test_matching_session_aliases_preserve_actual_names():
    result = native_request_headers({"session_id": "a", "session-id": "a"})
    assert result["session_id"] == result["session-id"] == "a"


def test_request_id_is_unique_across_distinct_requests():
    a, b = native_request_headers({}), native_request_headers({})
    assert uuid.UUID(a["x-client-request-id"]) != uuid.UUID(b["x-client-request-id"])
