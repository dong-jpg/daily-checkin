import csv
import io
import json
import os
import sqlite3
import subprocess
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path

from .config import valid_uid, validate_site
from .models import Observation, SiteConfig

TERMINAL_STATES = {"success", "already", "pending", "uncertain"}
RESULT_STATES = TERMINAL_STATES | {
    "needs_login", "needs_verification", "identity_mismatch", "rate_limited",
    "unsupported", "failed", "skipped", "due", "ready",
}


def default_data_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "DailyCheckin"
    return Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "daily-checkin"


def ensure_private_directory(path: Path) -> None:
    path = Path(path)
    created = not path.exists()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        path.chmod(0o700)
    elif created:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        identity = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True,
                                  text=True, check=True, creationflags=flags)
        sid = next(csv.reader(io.StringIO(identity.stdout.strip())))[-1]
        if not sid.startswith("S-1-"):
            raise RuntimeError("Cannot determine private storage identity")
        result = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r",
                                 f"*{sid}:(OI)(CI)F", "/grant:r", "*S-1-5-18:(OI)(CI)F"],
                                capture_output=True, creationflags=flags)
        if result.returncode:
            raise RuntimeError("Cannot protect private storage directory")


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
            """)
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
                    # Re-initializing built-ins must never erase imported bindings or user settings.
                    if incoming.source == "builtin":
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
        if not changes or set(changes) - {"enabled", "login_method", "solver"}:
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

    def begin_attempt(self, site_id: str, uid: str, day: str, now: float) -> bool:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            account = db.execute("SELECT * FROM sites WHERE id=?", (site_id,)).fetchone()
            if not account or self._decode(account).expected_uid != uid:
                raise ValueError("Mutation identity is not the bound account")
            row = db.execute("SELECT * FROM receipts WHERE site_id=? AND uid=? AND day=?", (site_id, uid, day)).fetchone()
            if row and (row["state"] in TERMINAL_STATES or row["attempts"] >= 3 or now < row["retry_at"]):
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
        retry_at = now + max(0, observation.retry_after or 0)
        with self._connection() as db:
            db.execute("""INSERT INTO receipts(site_id,uid,day,state,message,reward,reward_unit,retry_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(site_id,uid,day) DO UPDATE SET
                       state=excluded.state,message=excluded.message,reward=excluded.reward,
                       reward_unit=excluded.reward_unit,retry_at=MAX(receipts.retry_at,excluded.retry_at),
                       updated_at=excluded.updated_at""",
                       (site_id, uid, day, observation.state, observation.message[:300], observation.reward,
                        observation.reward_unit, retry_at, now))

    def latest_results(self) -> dict[str, dict]:
        with self._connection() as db:
            rows = db.execute("""SELECT site_id,state,message,day,reward,reward_unit,updated_at
                                 FROM receipts ORDER BY updated_at""").fetchall()
        return {row["site_id"]: {k: row[k] for k in row.keys() if k != "site_id"} for row in rows}
