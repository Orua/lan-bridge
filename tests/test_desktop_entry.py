import os
from pathlib import Path
import subprocess
import sys


def test_redirected_backend_banner_on_western_windows(tmp_path):
    """Exercise the packaged entry path with a legacy Windows stdout encoding."""
    root = Path(__file__).resolve().parents[1]
    config = tmp_path / "配置" / "bridge.yaml"
    program = """
import runpy, sys
from unittest.mock import patch
assert sys.stdout.encoding.lower() == "cp1252"
sys.argv = ["_entry.py", "start", "-c", sys.argv[1]]
with patch("uvicorn.run") as serve:
    try:
        runpy.run_path("_entry.py", run_name="__main__")
    except SystemExit as exc:
        assert exc.code == 0
    serve.assert_called_once()
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(config)], cwd=root,
        env={**os.environ, "USERPROFILE": str(tmp_path), "HOME": str(tmp_path),
             "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"},
        capture_output=True, timeout=30, check=True,
    )
    banner = result.stdout.decode("utf-8")
    assert "服务地址: http://127.0.0.1:8765" in banner
    assert str(config) in banner
