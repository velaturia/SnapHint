from __future__ import annotations

import faulthandler
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import IO


_crash_log: IO[bytes] | None = None


def setup_diagnostics() -> None:
    global _crash_log
    try:
        folder = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "SnapAI" / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(folder / "snapai.log", maxBytes=512 * 1024, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.basicConfig(level=logging.WARNING, handlers=[handler])

        crash_path = folder / "crash.log"
        if crash_path.exists() and crash_path.stat().st_size > 512 * 1024:
            crash_path.replace(folder / "crash.previous.log")
        _crash_log = crash_path.open("ab")
        faulthandler.enable(file=_crash_log)
    except OSError:
        logging.warning("Could not open diagnostics", exc_info=True)
