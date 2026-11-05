"""Application constants; importing this module performs no I/O."""

import os
from pathlib import Path

ORIGIN = "https://linux.do"
HOST = "127.0.0.1"
PORT = 8771


def default_data_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    return (Path(local) if local else Path.home() / "AppData" / "Local") / "LinuxDoReader"
