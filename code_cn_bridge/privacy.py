"""Bounded, explicitly time-limited diagnostics; never capture request headers."""
from __future__ import annotations

import time
import json
from pathlib import Path

DEFAULT_DIAGNOSTICS = {"capture_content": False, "capture_until": 0, "max_body_bytes": 16384}


def diagnostic_policy(config) -> dict:
    data = getattr(config, "data", getattr(config, "_data", {}))
    settings = data.get("server", {}).get("diagnostics", {})
    try:
        until = float(settings.get("capture_until", 0))
        active = settings.get("capture_content") is True and time.time() < until <= time.time() + 3600
        limit = max(0, min(int(settings.get("max_body_bytes", 16384)), 65536))
    except (AttributeError, TypeError, ValueError, OverflowError):
        active, until, limit = False, 0, 0
    return {"content_capture_active": active, "capture_until": until, "max_body_bytes": limit}


def prune_diagnostic_captures(directory: Path) -> None:
    """Only this implementation's content files; leave legacy logs untouched."""
    files = sorted(directory.glob("private-v1-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for index, path in enumerate(files):
        try:
            expires = float(json.loads(path.read_text(encoding="utf-8")).get("expires_at", 0))
        except (ValueError, TypeError, OSError):
            expires = 0
        if index >= 9 or time.time() >= expires or time.time() - path.stat().st_mtime >= 3600:
            path.unlink(missing_ok=True)
