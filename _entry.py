"""Entry point for the Windows backend bundled with Electron."""

import sys

from code_cn_bridge.cli import main


if __name__ == "__main__":
    # The frozen interpreter may ignore PYTHONIOENCODING. Electron reads both
    # pipes as UTF-8, even on Windows profiles whose ANSI code page is 1252.
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors="replace")
    main()
