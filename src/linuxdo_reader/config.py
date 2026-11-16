"""Application constants; importing this module performs no I/O."""

import os
from pathlib import Path
import sys

ORIGIN = "https://linux.do"
HOST = "127.0.0.1"
PORT = 8771


def default_data_dir() -> Path:
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        return (Path(local) if local else Path.home() / "AppData" / "Local") / "LinuxDoReader"
    local = os.environ.get("XDG_DATA_HOME")
    base = Path(local) if local and Path(local).is_absolute() else Path.home() / ".local" / "share"
    return base / "linuxdo-reader"


def default_browser_channel() -> str:
    return "msedge" if sys.platform == "win32" else "chromium"
