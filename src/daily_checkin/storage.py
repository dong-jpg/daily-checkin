import ctypes
import json
import os
import sqlite3
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import asdict, replace
from functools import lru_cache
from pathlib import Path

from .config import valid_uid, validate_site
from .models import Observation, SiteConfig

TERMINAL_STATES = {"success", "already", "pending", "uncertain"}
RESULT_STATES = TERMINAL_STATES | {
    "needs_login", "needs_verification", "identity_mismatch", "rate_limited",
    "unsupported", "failed", "skipped", "due", "ready",
}


def _retry_delay(observation: Observation) -> int:
    delay = observation.retry_after
    if type(delay) is int and delay > 0:
        return delay
    return 600 if observation.state == "rate_limited" else 0


def default_data_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "DailyCheckin"
    return Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "daily-checkin"


def _check_windows_permissions(success) -> None:
    if not success:
        raise RuntimeError("Cannot protect private storage permissions")


class _WindowsFileInformation(ctypes.Structure):
    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("created", wintypes.FILETIME), ("accessed", wintypes.FILETIME), ("written", wintypes.FILETIME),
        ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD), ("size_low", wintypes.DWORD),
        ("links", wintypes.DWORD), ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD),
    ]


class _WindowsPermissions:
    def __init__(self):
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        pointer, dword, handle = ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE
        dword_pointer = ctypes.POINTER(dword)
        signatures = [
            (self.kernel, "GetCurrentProcess", handle, []),
            (self.kernel, "CloseHandle", wintypes.BOOL, [handle]),
            (self.kernel, "LocalFree", pointer, [pointer]),
            (self.kernel, "CreateFileW", handle,
             [wintypes.LPCWSTR, dword, dword, pointer, dword, dword, handle]),
            (self.kernel, "GetFileInformationByHandle", wintypes.BOOL,
             [handle, ctypes.POINTER(_WindowsFileInformation)]),
            (self.advapi, "OpenProcessToken", wintypes.BOOL, [handle, dword, ctypes.POINTER(handle)]),
            (self.advapi, "GetTokenInformation", wintypes.BOOL,
             [handle, ctypes.c_int, pointer, dword, dword_pointer]),
            (self.advapi, "ConvertSidToStringSidW", wintypes.BOOL,
             [pointer, ctypes.POINTER(wintypes.LPWSTR)]),
            (self.advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW", wintypes.BOOL,
             [wintypes.LPCWSTR, dword, ctypes.POINTER(pointer), dword_pointer]),
            (self.advapi, "ConvertSecurityDescriptorToStringSecurityDescriptorW", wintypes.BOOL,
             [pointer, dword, dword, ctypes.POINTER(wintypes.LPWSTR), dword_pointer]),
            (self.advapi, "GetKernelObjectSecurity", wintypes.BOOL,
             [handle, dword, pointer, dword, dword_pointer]),
            (self.advapi, "SetKernelObjectSecurity", wintypes.BOOL, [handle, dword, pointer]),
        ]
        for library, name, result, arguments in signatures:
            function = getattr(library, name)
            function.restype, function.argtypes = result, arguments
        sid = self._current_sid()
        self.descriptors = {
            directory: self._descriptor(f"D:P(A;{flags};FA;;;SY)(A;{flags};FA;;;{sid})")
            for directory, flags in ((True, "OICI"), (False, ""))
        }
        self.expected = {directory: self._sddl(descriptor) for directory, descriptor in self.descriptors.items()}

    def _current_sid(self) -> str:
        token = wintypes.HANDLE()
        _check_windows_permissions(self.advapi.OpenProcessToken(self.kernel.GetCurrentProcess(), 8,
                                                               ctypes.byref(token)))
        try:
            size = wintypes.DWORD()
            self.advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
            _check_windows_permissions(size.value)
            user = ctypes.create_string_buffer(size.value)
            _check_windows_permissions(self.advapi.GetTokenInformation(token, 1, user, size.value,
                                                                      ctypes.byref(size)))
            sid = ctypes.cast(user, ctypes.POINTER(ctypes.c_void_p))[0]
            text = wintypes.LPWSTR()
            _check_windows_permissions(self.advapi.ConvertSidToStringSidW(sid, ctypes.byref(text)))
            try:
                return text.value
            finally:
                self.kernel.LocalFree(text)
        finally:
            self.kernel.CloseHandle(token)

    def _descriptor(self, sddl: str):
        descriptor, size = ctypes.c_void_p(), wintypes.DWORD()
        _check_windows_permissions(self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), ctypes.byref(size),
        ))
        try:
            return ctypes.create_string_buffer(ctypes.string_at(descriptor, size.value), size.value)
        finally:
            self.kernel.LocalFree(descriptor)

    def _sddl(self, descriptor) -> str:
        text = wintypes.LPWSTR()
        _check_windows_permissions(self.advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, 4, ctypes.byref(text), None,
        ))
        try:
            return text.value
        finally:
            self.kernel.LocalFree(text)

    def _is_private(self, handle, *, directory: bool) -> bool:
        size = wintypes.DWORD()
        self.advapi.GetKernelObjectSecurity(handle, 4, None, 0, ctypes.byref(size))
        _check_windows_permissions(size.value)
        descriptor = ctypes.create_string_buffer(size.value)
        _check_windows_permissions(self.advapi.GetKernelObjectSecurity(handle, 4, descriptor, size.value,
                                                                     ctypes.byref(size)))
        sddl = self._sddl(descriptor)
        return sddl.startswith("D:P") and sddl.partition("(")[2] == self.expected[directory].partition("(")[2]

    def protect(self, path: Path, *, directory: bool) -> None:
        # Open only this object, not a reparse target. Kernel-object ACL writes
        # do not implicitly recurse into children or follow their aliases.
        handle = self.kernel.CreateFileW(str(path), 0x60080, 7, None, 3, 0x02200000, None)
        _check_windows_permissions(handle != wintypes.HANDLE(-1).value)
        try:
            info = _WindowsFileInformation()
            _check_windows_permissions(self.kernel.GetFileInformationByHandle(handle, ctypes.byref(info)))
            _check_windows_permissions(not info.attributes & 0x400 and bool(info.attributes & 0x10) == directory
                                       and (directory or info.links == 1))
            if not self._is_private(handle, directory=directory):
                # Replace the entire DACL, including legacy explicit grants.
                _check_windows_permissions(self.advapi.SetKernelObjectSecurity(
                    handle, 4 | 0x80000000, self.descriptors[directory],
                ))
                _check_windows_permissions(self._is_private(handle, directory=directory))
        finally:
            self.kernel.CloseHandle(handle)


@lru_cache(maxsize=1)
def _windows_permissions() -> _WindowsPermissions:
    # Cache native bindings/identity only; never cache whether a path is private.
    return _WindowsPermissions()


def _protect_windows_path(path: Path, *, directory: bool) -> None:
    _windows_permissions().protect(path, directory=directory)


def ensure_private_directory(path: Path) -> None:
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        path.chmod(0o700)
        return
    _protect_windows_path(path, directory=True)
    pending = [path]
    try:
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    child = Path(entry.path)
                    directory = entry.is_dir(follow_symlinks=False)
                    _protect_windows_path(child, directory=directory)
                    if directory:
                        pending.append(child)
    except OSError:
        raise RuntimeError("Cannot protect private storage permissions") from None


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir).resolve()
        ensure_private_directory(self.data_dir)
        self.path = self.data_dir / "checkin.sqlite3"
        with self._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sites (
                    id TEXT PRIMARY KEY, origin TEXT NOT NULL UNIQUE, config TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS receipts (
                    site_id TEXT NOT NULL, uid TEXT NOT NULL, day TEXT NOT NULL,
                    state TEXT NOT NULL, message TEXT NOT NULL DEFAULT '', reward REAL,
                    reward_unit TEXT NOT NULL DEFAULT 'quota', attempts INTEGER NOT NULL DEFAULT 0,
                    last_attempt REAL NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (site_id, uid, day)
                );
                CREATE TABLE IF NOT EXISTS cooldowns (
                    site_id TEXT NOT NULL, uid TEXT NOT NULL, read_retry_at REAL NOT NULL,
                    PRIMARY KEY (site_id, uid)
                );
                CREATE TABLE IF NOT EXISTS lotteries (
                    site_id TEXT NOT NULL, uid TEXT NOT NULL, day TEXT NOT NULL,
                    report TEXT NOT NULL, updated_at REAL NOT NULL,
                    PRIMARY KEY (site_id, uid, day)
                );
            """)
            # Backfill retained HTTP waits, not the default admission-only delay.
            db.execute("""INSERT INTO cooldowns(site_id,uid,read_retry_at)
                       SELECT site_id,uid,MAX(retry_at) FROM receipts
                       WHERE retry_at > last_attempt + 600 GROUP BY site_id,uid
                       ON CONFLICT(site_id,uid) DO UPDATE SET
                       read_retry_at=MAX(cooldowns.read_retry_at,excluded.read_retry_at)""")
        if os.name != "nt":
            self.path.chmod(0o600)

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _decode(row) -> SiteConfig:
        return SiteConfig(**json.loads(row["config"]))

    def list_sites(self) -> list[SiteConfig]:
        with self._connection() as db:
            return [self._decode(row) for row in db.execute("SELECT * FROM sites ORDER BY rowid")]

    def get_site(self, identifier: str) -> SiteConfig:
        with self._connection() as db:
            row = db.execute("SELECT * FROM sites WHERE id=?", (identifier,)).fetchone()
        if row is None:
            raise KeyError("Unknown site")
        return self._decode(row)

    def upsert_sites(self, sites: list[SiteConfig]) -> int:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            for incoming in sites:
                validate_site(incoming)
                existing = db.execute("SELECT * FROM sites WHERE origin=?", (incoming.origin,)).fetchone()
                if existing:
                    current = self._decode(existing)
                    if current.expected_uid and incoming.expected_uid and current.expected_uid != incoming.expected_uid:
                        raise ValueError("Account identity conflict; existing binding preserved")
                    # Re-initializing built-ins must never erase imported bindings or
                    # user settings. A stored config that predates the lottery field
                    # was never user-settable, so it adopts the built-in default.
                    if incoming.source == "builtin":
                        if "lottery" not in json.loads(existing["config"]) and incoming.lottery != "off":
                            db.execute("UPDATE sites SET config=? WHERE id=?",
                                       (json.dumps(asdict(replace(current, lottery=incoming.lottery))),
                                        current.id))
                        continue
                    incoming = replace(current, name=incoming.name, enabled=incoming.enabled,
                                       expected_uid=current.expected_uid or incoming.expected_uid,
                                       source=incoming.source, version=current.version + 1)
                    db.execute("UPDATE sites SET config=? WHERE id=?", (json.dumps(asdict(incoming)), current.id))
                else:
                    db.execute("INSERT INTO sites VALUES(?,?,?)", (incoming.id, incoming.origin,
                                                                  json.dumps(asdict(incoming))))
        return len(sites)

    def update_site(self, identifier: str, **changes) -> SiteConfig:
        if not changes or set(changes) - {"enabled", "login_method", "login_surface", "solver", "lottery"}:
            raise ValueError("Unsupported configuration update")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM sites WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise KeyError("Unknown site")
            current = self._decode(row)
            site = replace(current, **changes, version=current.version + 1)
            validate_site(site)
            db.execute("UPDATE sites SET config=? WHERE id=?", (json.dumps(asdict(site)), identifier))
        return site

    def delete_site(self, identifier: str) -> None:
        # Removing a site also drops its local evidence, so re-adding the same
        # origin later starts from a clean version and attempt history.
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM sites WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise KeyError("Unknown site")
            db.execute("DELETE FROM receipts WHERE site_id=?", (identifier,))
            db.execute("DELETE FROM cooldowns WHERE site_id=?", (identifier,))
            db.execute("DELETE FROM lotteries WHERE site_id=?", (identifier,))
            db.execute("DELETE FROM sites WHERE id=?", (identifier,))

    def bind_identity(self, identifier: str, uid: str) -> SiteConfig:
        if not valid_uid(uid):
            raise ValueError("Invalid account identity")
        uid = str(uid)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM sites WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise KeyError("Unknown site")
            current = self._decode(row)
            if current.expected_uid and current.expected_uid != uid:
                raise ValueError("Account identity mismatch; original binding preserved")
            site = replace(current, expected_uid=uid, version=current.version + 1)
            db.execute("UPDATE sites SET config=? WHERE id=?", (json.dumps(asdict(site)), identifier))
        return site

    def receipt(self, site_id: str, uid: str, day: str) -> dict | None:
        with self._connection() as db:
            row = db.execute("SELECT * FROM receipts WHERE site_id=? AND uid=? AND day=?", (site_id, uid, day)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _read_allowed(db, site_id: str, uid: str, now: float) -> bool:
        row = db.execute("SELECT read_retry_at FROM cooldowns WHERE site_id=? AND uid=?",
                         (site_id, uid)).fetchone()
        return row is None or now >= row["read_retry_at"]

    def can_read(self, site_id: str, uid: str, now: float) -> bool:
        # A mutation's default cooldown must not delay its first recovery read.
        with self._connection() as db:
            return self._read_allowed(db, site_id, uid, now)

    @staticmethod
    def _record_read_cooldown(db, site_id: str, uid: str, observation: Observation, now: float) -> None:
        delay = _retry_delay(observation)
        if delay:
            db.execute("""INSERT INTO cooldowns(site_id,uid,read_retry_at) VALUES(?,?,?)
                       ON CONFLICT(site_id,uid) DO UPDATE SET
                       read_retry_at=MAX(cooldowns.read_retry_at,excluded.read_retry_at)""",
                       (site_id, uid, now + delay))

    def can_attempt(self, site_id: str, uid: str, day: str, now: float) -> bool:
        with self._connection() as db:
            if not self._read_allowed(db, site_id, uid, now):
                return False
            row = db.execute("SELECT * FROM receipts WHERE site_id=? AND uid=? AND day=?",
                             (site_id, uid, day)).fetchone()
            if row and (row["state"] in TERMINAL_STATES or row["attempts"] >= 3):
                return False
            retry_at = db.execute("SELECT MAX(retry_at) FROM receipts WHERE site_id=? AND uid=?",
                                  (site_id, uid)).fetchone()[0]
            return retry_at is None or now >= retry_at

    def record_preflight_failure(self, site_id: str, uid: str, day: str,
                                 observation: Observation, now: float) -> None:
        if observation.state not in {"failed", "rate_limited"}:
            raise ValueError("Only transient preflight failures consume retries")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._record_read_cooldown(db, site_id, uid, observation, now)
            row = db.execute("SELECT * FROM receipts WHERE site_id=? AND uid=? AND day=?",
                             (site_id, uid, day)).fetchone()
            if row and (row["state"] in TERMINAL_STATES or row["attempts"] >= 3 or now < row["retry_at"]):
                return
            retry_at = now + max(600, _retry_delay(observation))
            db.execute("""INSERT INTO receipts(site_id,uid,day,state,message,attempts,last_attempt,retry_at,updated_at)
                       VALUES(?,?,?,?,?,1,?,?,?) ON CONFLICT(site_id,uid,day) DO UPDATE SET
                       state=excluded.state,message=excluded.message,attempts=receipts.attempts+1,
                       last_attempt=excluded.last_attempt,retry_at=excluded.retry_at,updated_at=excluded.updated_at""",
                       (site_id, uid, day, observation.state, observation.message[:300], now, retry_at, now))

    def begin_attempt(self, site_id: str, uid: str, day: str, now: float,
                      *, expected_version: int | None = None) -> bool:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            account = db.execute("SELECT * FROM sites WHERE id=?", (site_id,)).fetchone()
            if not account or self._decode(account).expected_uid != uid:
                raise ValueError("Mutation identity is not the bound account")
            config = self._decode(account)
            if not config.enabled or (expected_version is not None and config.version != expected_version):
                return False
            if not self._read_allowed(db, site_id, uid, now):
                return False
            row = db.execute("SELECT * FROM receipts WHERE site_id=? AND uid=? AND day=?", (site_id, uid, day)).fetchone()
            if row and (row["state"] in TERMINAL_STATES or row["attempts"] >= 3):
                return False
            # Daily attempt counts reset; an account's persisted cooldown does not.
            retry_at = db.execute("SELECT MAX(retry_at) FROM receipts WHERE site_id=? AND uid=?",
                                  (site_id, uid)).fetchone()[0]
            if retry_at is not None and now < retry_at:
                return False
            db.execute("""INSERT INTO receipts(site_id,uid,day,state,attempts,last_attempt,retry_at,updated_at)
                       VALUES(?,?,?,'pending',1,?,?,?) ON CONFLICT(site_id,uid,day) DO UPDATE SET
                       state='pending',message='',attempts=receipts.attempts+1,last_attempt=excluded.last_attempt,
                       retry_at=excluded.retry_at,updated_at=excluded.updated_at""",
                       (site_id, uid, day, now, now + 600, now))
        return True

    def record_result(self, site_id: str, uid: str, day: str, observation: Observation, now: float) -> None:
        if observation.state not in RESULT_STATES:
            raise ValueError("Invalid result state")
        retry_at = now + _retry_delay(observation)
        with self._connection() as db:
            self._record_read_cooldown(db, site_id, uid, observation, now)
            db.execute("""INSERT INTO receipts(site_id,uid,day,state,message,reward,reward_unit,retry_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(site_id,uid,day) DO UPDATE SET
                       state=excluded.state,message=excluded.message,reward=excluded.reward,
                       reward_unit=excluded.reward_unit,retry_at=MAX(receipts.retry_at,excluded.retry_at),
                       updated_at=excluded.updated_at
                       WHERE receipts.state NOT IN ('success','already')""",
                       (site_id, uid, day, observation.state, observation.message[:300], observation.reward,
                        observation.reward_unit, retry_at, now))

    def latest_results(self) -> dict[str, dict]:
        with self._connection() as db:
            rows = db.execute("""SELECT site_id,state,message,day,reward,reward_unit,updated_at
                                 FROM receipts ORDER BY updated_at""").fetchall()
        return {row["site_id"]: {k: row[k] for k in row.keys() if k != "site_id"} for row in rows}

    def record_lottery(self, site_id: str, uid: str, day: str, report: dict, now: float) -> None:
        """One report per site and day; a later run replaces the same day's copy."""
        if not isinstance(report, dict) or not isinstance(day, str) or not day:
            raise ValueError("Invalid lottery report")
        try:
            payload = json.dumps(report, allow_nan=False)
        except (TypeError, ValueError):
            raise ValueError("Invalid lottery report") from None
        with self._connection() as db:
            db.execute("""INSERT INTO lotteries(site_id,uid,day,report,updated_at)
                       VALUES(?,?,?,?,?) ON CONFLICT(site_id,uid,day) DO UPDATE SET
                       report=excluded.report,updated_at=excluded.updated_at""",
                       (site_id, uid, day, payload, now))

    def latest_lotteries(self) -> dict[str, dict]:
        with self._connection() as db:
            rows = db.execute("""SELECT site_id,report FROM lotteries
                                 ORDER BY updated_at""").fetchall()
        reports = {}
        for row in rows:
            try:
                report = json.loads(row["report"])
            except ValueError:
                continue
            if isinstance(report, dict):
                reports[row["site_id"]] = report
        return reports
