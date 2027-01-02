from __future__ import annotations

import multiprocessing
import sys


def _configure_utf8_stdio() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main() -> None:
    multiprocessing.freeze_support()
    _configure_utf8_stdio()
    from personal_agent.cli import app

    app()


if __name__ == "__main__":
    main()
