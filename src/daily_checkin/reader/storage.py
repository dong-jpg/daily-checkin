"""Transactional local state. Reads never contact a browser or the website."""

from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
import threading
from uuid import uuid4

from .models import (
    ORIGIN, REASONS, RUN_STATES, Evidence, Identity, PostKey, RunOptions,
    Topic, _integer, _number, _require,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, mode TEXT NOT NULL, state TEXT NOT NULL, reason TEXT,
    started_at REAL NOT NULL, deadline REAL NOT NULL, active_seconds REAL NOT NULL,
    restart_count INTEGER NOT NULL, options TEXT NOT NULL, origin TEXT, user_id INTEGER
);
CREATE TABLE IF NOT EXISTS queue (
    run_id TEXT NOT NULL REFERENCES runs(id), position INTEGER NOT NULL,
    topic_id INTEGER NOT NULL, category_id INTEGER NOT NULL, posts_count INTEGER NOT NULL,
    next_post INTEGER NOT NULL, state TEXT NOT NULL, PRIMARY KEY(run_id, topic_id)
);
CREATE TABLE IF NOT EXISTS posts (
    origin TEXT NOT NULL, user_id INTEGER NOT NULL, run_id TEXT NOT NULL REFERENCES runs(id),
    topic_id INTEGER NOT NULL, post_number INTEGER NOT NULL, kind TEXT NOT NULL,
    PRIMARY KEY(origin, user_id, run_id, topic_id, post_number, kind)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
    at REAL NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_at ON events(at);
CREATE TABLE IF NOT EXISTS restriction (
    id INTEGER PRIMARY KEY CHECK(id = 1), reason TEXT NOT NULL,
    imposed_at REAL NOT NULL, until REAL, min_clear_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS active_usage (day TEXT PRIMARY KEY, seconds REAL NOT NULL);
CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY, fetched_at REAL NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS triggers (
    trigger_id TEXT PRIMARY KEY, claimed_at REAL NOT NULL
);
"""
_QUEUE_STATES = frozenset(("queued", "reading", "partial", "completed", "uncertain", "skipped"))
_POST_KINDS = ("observed", "acknowledged", "uncertain")
_EVENT_FIELDS = (
    "kind", "at", "topic_id", "post_numbers", "status", "reason", "wait_seconds",
    "visibility", "duration_ms",
)
_SHANGHAI = timezone(timedelta(hours=8))
_TRIGGER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")


def validate_trigger_id(trigger_id: str) -> None:
    """Accept bounded activation identifiers, never arbitrary command or log text."""
    _require(isinstance(trigger_id, str) and 1 <= len(trigger_id) <= 128
             and _TRIGGER_ID.fullmatch(trigger_id) is not None)


class Store:
    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA synchronous = FULL")
        self._db.executescript(_SCHEMA)

    @contextmanager
    def _transaction(self):
        with self._lock:
            _require(self._db is not None)
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._db.rollback()
                raise
            else:
                self._db.commit()

    def _get_meta(self, key, default=None):
        row = self._db.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def _set_meta(self, key, value):
        self._db.execute("INSERT INTO metadata VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                         "SET value = excluded.value", (key, json.dumps(value)))

    def _clock(self, now):
        _require(_number(now, maximum=253402214399))
        previous = self._get_meta("clock_highwater", now)
        effective = max(now, previous)
        self._set_meta("clock_highwater", effective)
        return effective, now < previous

    def _bound_identity(self):
        value = self._get_meta("identity")
        return Identity(**value) if value else None

    def _run_row(self, run_id):
        _require(isinstance(run_id, str) and 0 < len(run_id) <= 64)
        row = self._db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        _require(row is not None, "not_running")
        return row

    @staticmethod
    def _run_dict(row):
        result = {key: row[key] for key in (
            "id", "mode", "state", "reason", "started_at", "deadline", "active_seconds",
            "restart_count", "options",
        )}
        result["options"] = json.loads(result["options"])
        return result

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    def bind_identity(self, identity: Identity) -> None:
        _require(isinstance(identity, Identity))
        with self._transaction():
            existing = self._bound_identity()
            if existing is not None:
                _require((existing.origin, existing.user_id) == (identity.origin, identity.user_id),
                         "identity_mismatch")
            self._set_meta("identity", asdict(identity))

    def identity(self) -> Identity | None:
        with self._transaction():
            return self._bound_identity()

    def register_trigger(self, trigger_id: str, now: float) -> bool:
        """Durably claim one attempt; a failed attempt never releases its trigger."""
        validate_trigger_id(trigger_id)
        with self._transaction():
            effective, _ = self._clock(now)
            return self._db.execute(
                "INSERT OR IGNORE INTO triggers(trigger_id, claimed_at) VALUES (?, ?)",
                (trigger_id, effective),
            ).rowcount == 1

    def create_run(self, mode: str, options: RunOptions, now: float) -> dict:
        _require(mode in ("reading", "diagnosing"))
        _require(isinstance(options, RunOptions), "invalid_options")
        options.validate()
        with self._transaction():
            effective, _ = self._clock(now)
            user = self._bound_identity()
            run_id = uuid4().hex
            self._db.execute("INSERT INTO runs VALUES (?, ?, ?, NULL, ?, ?, 0, 0, ?, ?, ?)",
                             (run_id, mode, mode, effective, effective + options.max_run_seconds,
                              json.dumps(asdict(options)), user.origin if user else None,
                              user.user_id if user else None))
            return self._run_dict(self._run_row(run_id))

    def run(self, run_id: str) -> dict:
        with self._transaction():
            return self._run_dict(self._run_row(run_id))

    def latest_run(self) -> dict | None:
        with self._transaction():
            row = self._db.execute("SELECT * FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
            return self._run_dict(row) if row else None

    def update_run(self, run_id: str, **changes) -> None:
        _require(set(changes) <= {"state", "reason", "active_seconds"})
        if "state" in changes:
            _require(isinstance(changes["state"], str) and changes["state"] in RUN_STATES)
        if "reason" in changes:
            _require(changes["reason"] is None or
                     (isinstance(changes["reason"], str) and changes["reason"] in REASONS))
        if "active_seconds" in changes:
            _require(_number(changes["active_seconds"]))
        with self._transaction():
            row = self._run_row(run_id)
            if "active_seconds" in changes:
                _require(changes["active_seconds"] >= row["active_seconds"])
            if changes:
                columns = ", ".join(f"{key} = ?" for key in changes)
                self._db.execute(f"UPDATE runs SET {columns} WHERE id = ?",
                                 (*changes.values(), run_id))

    def interrupt_unfinished(self, now: float) -> None:
        with self._transaction():
            self._clock(now)
            self._db.execute("UPDATE runs SET state = 'interrupted', reason = 'interrupted' "
                             "WHERE state IN ('reading', 'diagnosing', 'settling', 'resting', "
                             "'stopping', 'recovering')")

    def set_queue(self, run_id: str, topics: list[Topic]) -> None:
        _require(isinstance(topics, list) and len(topics) <= 100
                 and all(isinstance(topic, Topic) for topic in topics))
        _require(len({topic.topic_id for topic in topics}) == len(topics))
        with self._transaction():
            self._run_row(run_id)
            self._db.execute("DELETE FROM queue WHERE run_id = ?", (run_id,))
            self._db.executemany("INSERT INTO queue VALUES (?, ?, ?, ?, ?, 1, 'queued')", [
                (run_id, position, topic.topic_id, topic.category_id, topic.posts_count)
                for position, topic in enumerate(topics)
            ])

    def queue(self, run_id: str) -> list[dict]:
        with self._transaction():
            self._run_row(run_id)
            rows = self._db.execute("SELECT topic_id, category_id, posts_count, next_post, state "
                                    "FROM queue WHERE run_id = ? ORDER BY position", (run_id,))
            return [dict(row) for row in rows]

    def checkpoint(self, run_id: str, topic_id: int, next_post: int, state: str) -> None:
        _require(_integer(topic_id) and _integer(next_post))
        _require(isinstance(state, str) and state in _QUEUE_STATES)
        with self._transaction():
            self._run_row(run_id)
            changed = self._db.execute("UPDATE queue SET next_post = ?, state = ? "
                                       "WHERE run_id = ? AND topic_id = ?",
                                       (next_post, state, run_id, topic_id)).rowcount
            _require(changed == 1)

    def record(self, run_id: str, identity: Identity, event: Evidence) -> None:
        _require(isinstance(identity, Identity) and isinstance(event, Evidence))
        with self._transaction():
            bound = self._bound_identity()
            _require(bound is not None and (bound.origin, bound.user_id) ==
                     (identity.origin, identity.user_id), "identity_mismatch")
            run = self._run_row(run_id)
            if run["user_id"] is None:
                self._db.execute("UPDATE runs SET origin = ?, user_id = ? WHERE id = ?",
                                 (identity.origin, identity.user_id, run_id))
            else:
                _require((run["origin"], run["user_id"]) == (identity.origin, identity.user_id),
                         "identity_mismatch")
            effective, _ = self._clock(event.at)
            if event.kind in _POST_KINDS:
                self._db.executemany("INSERT OR IGNORE INTO posts VALUES (?, ?, ?, ?, ?, ?)", [
                    (identity.origin, identity.user_id, run_id, event.topic_id, post, event.kind)
                    for post in set(event.post_numbers)
                ])
            self._db.execute("INSERT INTO events(run_id, at, payload) VALUES (?, ?, ?)",
                             (run_id, event.at, json.dumps(
                                 {key: getattr(event, key) for key in _EVENT_FIELDS})))
            self._prune_events(effective)

    def _prune_events(self, now):
        self._db.execute("DELETE FROM events WHERE at < ?", (now - 14 * 86400,))
        self._db.execute("DELETE FROM events WHERE id <= "
                         "(SELECT id FROM events ORDER BY id DESC LIMIT 1 OFFSET 10000)")

    def post_sets(self, run_id: str, topic_id: int | None = None) -> dict[str, list[PostKey]]:
        _require(topic_id is None or _integer(topic_id))
        with self._transaction():
            self._run_row(run_id)
            rows = self._db.execute("SELECT topic_id, post_number, kind FROM posts "
                                    "WHERE run_id = ? AND (? IS NULL OR topic_id = ?) "
                                    "ORDER BY topic_id, post_number", (run_id, topic_id, topic_id))
            result = {kind: [] for kind in _POST_KINDS}
            for row in rows:
                result[row["kind"]].append(PostKey(row["topic_id"], row["post_number"]))
            return result

    def restrict(self, reason: str, now: float, wait_seconds: float | None = None) -> None:
        _require(isinstance(reason, str) and reason in REASONS)
        _require(wait_seconds is None or _number(wait_seconds))
        with self._transaction():
            effective, _ = self._clock(now)
            old = self._db.execute("SELECT * FROM restriction WHERE id = 1").fetchone()
            until = None if wait_seconds is None else effective + wait_seconds
            minimum = until if until is not None else effective
            if old:
                minimum = max(minimum, old["min_clear_at"])
                until = None if until is None or old["until"] is None else max(until, old["until"])
            self._db.execute("INSERT INTO restriction VALUES (1, ?, ?, ?, ?) "
                             "ON CONFLICT(id) DO UPDATE SET reason = excluded.reason, "
                             "imposed_at = excluded.imposed_at, until = excluded.until, "
                             "min_clear_at = excluded.min_clear_at",
                             (reason, effective, until, minimum))

    def restriction(self, now: float) -> dict | None:
        with self._transaction():
            _, rollback = self._clock(now)
            row = self._db.execute("SELECT * FROM restriction WHERE id = 1").fetchone()
            if not row:
                return None
            return {"reason": row["reason"], "imposed_at": row["imposed_at"],
                    "until": row["until"], "clock_rollback": rollback,
                    "eligible": not rollback and now >= row["min_clear_at"]}

    def clear_restriction(self, now: float, *, explicit: bool) -> None:
        _require(explicit is True, "invalid_action")
        with self._transaction():
            _, rollback = self._clock(now)
            _require(not rollback, "clock_rollback")
            row = self._db.execute("SELECT * FROM restriction WHERE id = 1").fetchone()
            if row:
                _require(now >= row["min_clear_at"], "cooldown_active")
                # This is evidence of user intent only, never proof the server accepted a request.
                self._set_meta("restriction_clear_intent", {"at": now, "explicit": True,
                                                           "unknown_wait": row["until"] is None})
                self._db.execute("DELETE FROM restriction WHERE id = 1")

    def consume_restart(self, run_id: str) -> bool:
        with self._transaction():
            self._run_row(run_id)
            return self._db.execute("UPDATE runs SET restart_count = 1 "
                                    "WHERE id = ? AND restart_count = 0", (run_id,)).rowcount == 1

    def add_active(self, seconds: float, now: float) -> None:
        _require(_number(seconds))
        with self._transaction():
            effective, _ = self._clock(now)
            day = datetime.fromtimestamp(effective, _SHANGHAI).date().isoformat()
            self._db.execute("INSERT INTO active_usage VALUES (?, ?) ON CONFLICT(day) DO UPDATE "
                             "SET seconds = active_usage.seconds + excluded.seconds",
                             (day, seconds))

    def active_today(self, now: float) -> float:
        with self._transaction():
            effective, _ = self._clock(now)
            day = datetime.fromtimestamp(effective, _SHANGHAI).date().isoformat()
            row = self._db.execute("SELECT seconds FROM active_usage WHERE day = ?",
                                   (day,)).fetchone()
            return row[0] if row else 0.0

    def save_summary(self, summary: dict) -> None:
        _require(isinstance(summary, dict) and _integer(summary.get("user_id"))
                 and summary.get("origin") == ORIGIN and summary.get("window") == "lifetime"
                 and _number(summary.get("fetched_at"), maximum=253402214399)
                 and isinstance(summary.get("metrics"), dict))
        clean = {key: summary[key] for key in ("user_id", "origin", "fetched_at", "window")}
        clean["metrics"] = {key: summary["metrics"][key] for key in
                            ("posts_read_count", "topics_entered", "time_read")
                            if _integer(summary["metrics"].get(key), minimum=0)}
        with self._transaction():
            user = self._bound_identity()
            _require(user is not None and user.user_id == clean["user_id"], "identity_mismatch")
            self._clock(clean["fetched_at"])
            self._db.execute("INSERT INTO summaries(fetched_at, payload) VALUES (?, ?)",
                             (clean["fetched_at"], json.dumps(clean)))
            self._db.execute("DELETE FROM summaries WHERE id NOT IN "
                             "(SELECT id FROM summaries ORDER BY fetched_at DESC, id DESC LIMIT 2)")

    def summaries(self) -> list[dict]:
        with self._transaction():
            return [json.loads(row[0]) for row in self._db.execute(
                "SELECT payload FROM summaries ORDER BY fetched_at, id")]

    def export_events(self) -> list[dict]:
        with self._transaction():
            self._prune_events(self._get_meta("clock_highwater", 0))
            events = []
            for row in self._db.execute("SELECT run_id, payload FROM events ORDER BY id"):
                payload = json.loads(row["payload"])
                # Older databases may contain fields outside the current export contract.
                events.append({"run_id": row["run_id"], **{
                    key: payload[key] for key in _EVENT_FIELDS if key in payload
                }})
            return events
