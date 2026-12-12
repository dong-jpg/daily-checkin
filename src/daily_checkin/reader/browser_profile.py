"""Reclaim only this tool's browser markers after a proven process exit."""

import ctypes
import json
import os
from pathlib import Path
import re
import socket
import stat
import sys
import uuid

from .models import ReaderError

_PROFILE = ".linuxdo-reader-profile"
_PROCESS = ".linuxdo-reader-process"
_ARTIFACTS = ("DevToolsActivePort", "SingletonSocket", "SingletonCookie", "SingletonLock")
_LEGACY_PROFILE = "LinuxDoReader dedicated profile\n"
_OWNER = "linuxdo-reader"


def _boot_id() -> str | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        return str(uuid.UUID(value))
    except (OSError, ValueError, UnicodeError):
        return None


def _pid_state(pid: int) -> str:
    """Never use os.kill on Windows: it can terminate instead of probing."""
    if sys.platform == "win32":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
        kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return "dead" if ctypes.get_last_error() == 87 else "unknown"
        try:
            code = ctypes.c_ulong()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                return "unknown"
            return "alive" if code.value == 259 else "dead"
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "dead"
    except OSError:
        return "unknown"
    return "alive"


def _snapshot(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)


def _read_marker(path: Path) -> str:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_size > 4096
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & 0x400
    ):
        raise ReaderError("manual_close_required")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "r", encoding="ascii") as handle:
        opened = os.fstat(handle.fileno())
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise ReaderError("manual_close_required")
        value = handle.read(4097)
    if len(value) > 4096:
        raise ReaderError("manual_close_required")
    return value


def _write_marker(path: Path, value: dict, *, replace=False):
    raw = json.dumps(value, sort_keys=True) + "\n"
    if not replace:
        with path.open("x", encoding="ascii") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        return
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="ascii") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class BrowserProfile:
    def __init__(self, path: Path):
        self.path = path
        self.profile_id = None
        self._record = None

    def prepare(self):
        try:
            self._prepare()
        except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
            raise ReaderError("manual_close_required") from None

    def _prepare(self):
        marker = self.path / _PROFILE
        artifacts = any(_snapshot(self.path / name) for name in (_PROCESS, *_ARTIFACTS))
        if _snapshot(marker) is None:
            if self.path.exists() and any(self.path.iterdir()):
                raise ReaderError("manual_close_required")
            self.path.mkdir(parents=True, exist_ok=True)
            owner = {"version": 1, "owner": _OWNER, "profile_id": uuid.uuid4().hex}
            _write_marker(marker, owner)
        else:
            raw = _read_marker(marker)
            if raw == _LEGACY_PROFILE:
                if artifacts:
                    raise ReaderError("manual_close_required")
                owner = {"version": 1, "owner": _OWNER, "profile_id": uuid.uuid4().hex}
                _write_marker(marker, owner, replace=True)
            else:
                owner = json.loads(raw)
        if (
            not isinstance(owner, dict)
            or set(owner) != {"version", "owner", "profile_id"}
            or type(owner["version"]) is not int
            or owner["version"] != 1
            or owner["owner"] != _OWNER
            or not isinstance(owner["profile_id"], str)
            or re.fullmatch(r"[0-9a-f]{32}", owner["profile_id"]) is None
        ):
            raise ReaderError("manual_close_required")
        self.profile_id = owner["profile_id"]
        if artifacts:
            record = self._read_process()
            current_boot = _boot_id()
            boot_changed = bool(
                current_boot is not None
                and record["boot_id"] is not None
                and current_boot != record["boot_id"]
            )
            # Even after a reboot, a reused live PID may now own new singleton files.
            # Leave that ambiguous case for an operator rather than deleting its entries.
            if _pid_state(record["pid"]) != "dead" or (
                not boot_changed and record["hostname"] != socket.gethostname()
            ):
                raise ReaderError("manual_close_required")
            self._remove_artifacts(record)

    def record_process(self, pid: int):
        if type(pid) is not int or not 0 < pid < 2**31 or self.profile_id is None:
            raise ReaderError("manual_close_required")
        record = {
            "version": 1,
            "owner": _OWNER,
            "profile_id": self.profile_id,
            "profile_path": str(self.path),
            "launch_id": uuid.uuid4().hex,
            "pid": pid,
            "boot_id": _boot_id(),
            "hostname": socket.gethostname(),
        }
        try:
            _write_marker(self.path / _PROCESS, record)
        except OSError:
            raise ReaderError("manual_close_required") from None
        self._record = record

    def release_after_exit(self):
        """Called only after the Popen handle confirms our own process exited."""
        if self._record is None:
            return
        try:
            self._remove_artifacts(self._record)
        except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
            raise ReaderError("manual_close_required") from None
        self._record = None

    def _read_process(self):
        record = json.loads(_read_marker(self.path / _PROCESS))
        if (
            not isinstance(record, dict)
            or set(record) != {
                "version", "owner", "profile_id", "profile_path", "launch_id", "pid",
                "boot_id", "hostname",
            }
            or type(record["version"]) is not int
            or record["version"] != 1
            or record["owner"] != _OWNER
            or record["profile_id"] != self.profile_id
            or record["profile_path"] != str(self.path)
            or not isinstance(record["launch_id"], str)
            or re.fullmatch(r"[0-9a-f]{32}", record["launch_id"]) is None
            or type(record["pid"]) is not int
            or not 0 < record["pid"] < 2**31
            or not isinstance(record["hostname"], str)
            or re.fullmatch(r"[A-Za-z0-9_.-]{1,255}", record["hostname"]) is None
            or (
                record["boot_id"] is not None
                and (
                    not isinstance(record["boot_id"], str)
                    or str(uuid.UUID(record["boot_id"])) != record["boot_id"]
                )
            )
        ):
            raise ReaderError("manual_close_required")
        return record

    def _remove_artifacts(self, record):
        names = (*_ARTIFACTS, _PROCESS)
        snapshots = {name: _snapshot(self.path / name) for name in names}
        owner_snapshot = _snapshot(self.path / _PROFILE)
        owner = json.loads(_read_marker(self.path / _PROFILE))
        if owner != {"version": 1, "owner": _OWNER, "profile_id": self.profile_id}:
            raise ReaderError("manual_close_required")
        if self._read_process() != record:
            raise ReaderError("manual_close_required")
        if snapshots["DevToolsActivePort"] is not None:
            lines = _read_marker(self.path / "DevToolsActivePort").splitlines()
            if (
                len(lines) != 2
                or not lines[0].isascii()
                or not lines[0].isdigit()
                or not 0 < int(lines[0]) < 65536
                or re.fullmatch(r"/devtools/browser/[a-zA-Z0-9-]+", lines[1]) is None
            ):
                raise ReaderError("manual_close_required")
        lock = snapshots["SingletonLock"]
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            snapshot = snapshots[name]
            if snapshot is None:
                continue
            if lock is None or not stat.S_ISLNK(snapshot[2]):
                raise ReaderError("manual_close_required")
            target = os.readlink(self.path / name)
            valid = {
                "SingletonLock": target == f"{record['hostname']}-{record['pid']}",
                "SingletonSocket": Path(target).is_absolute()
                and Path(target).name == "SingletonSocket",
                "SingletonCookie": re.fullmatch(r"[0-9]{1,64}", target) is not None,
            }[name]
            if not valid:
                raise ReaderError("manual_close_required")
        # The app's profile lock serializes tools. Also refuse unexpected on-disk changes.
        if (
            _snapshot(self.path / _PROFILE) != owner_snapshot
            or any(_snapshot(self.path / name) != snapshots[name] for name in names)
        ):
            raise ReaderError("manual_close_required")
        for name in names:
            if snapshots[name] is not None:
                if _snapshot(self.path / name) != snapshots[name]:
                    raise ReaderError("manual_close_required")
                # Only remove these entries; never follow a singleton link into /tmp.
                (self.path / name).unlink()
