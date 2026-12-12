from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import sqlite3

import pytest

from daily_checkin.reader.models import Evidence, Identity, PostKey, ReaderError, RunOptions, Topic
from daily_checkin.reader.storage import Store


@pytest.fixture
def store(tmp_path):
    instance = Store(tmp_path / "reader.sqlite3")
    yield instance
    instance.close()


def bound_run(store, now=1000):
    user = Identity(7, "reader")
    store.bind_identity(user)
    return user, store.create_run("reading", RunOptions(), now)


def test_activation_claim_survives_reopen_and_preserves_limits(tmp_path):
    path = tmp_path / "reader.sqlite3"
    store = Store(path)
    store.restrict("rate_limited", 1000, 120)
    store.add_active(123, 1000)
    assert store.register_trigger("boot:original", 1000) is True
    store.close()

    reopened = Store(path)
    try:
        assert reopened.register_trigger("boot:original", 1001) is False
        assert reopened.register_trigger("resume:next", 1001) is True
        assert reopened.restriction(1001)["reason"] == "rate_limited"
        assert reopened.active_today(1001) == 123
        assert reopened.latest_run() is None
    finally:
        reopened.close()


def test_activation_claim_is_atomic_across_connections(tmp_path):
    path = tmp_path / "reader.sqlite3"
    stores = [Store(path), Store(path)]
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(
                lambda store: store.register_trigger("boot:shared", 1000), stores
            ))
        assert sorted(claims) == [False, True]
    finally:
        for store in stores:
            store.close()


@pytest.mark.parametrize("trigger_id", ["", "x" * 129, "has space", "bad\nline", "中文", 3])
def test_activation_identifiers_reject_unbounded_or_unsafe_text(store, trigger_id):
    with pytest.raises(ReaderError, match="invalid_request"):
        store.register_trigger(trigger_id, 1000)


def test_acknowledgements_preserve_gaps_and_restart_allowance(tmp_path):
    path = tmp_path / "reader.sqlite3"
    store = Store(path)
    user, run = bound_run(store)
    store.record(run["id"], user, Evidence("acknowledged", 1001, 42, (1, 3)))
    assert store.post_sets(run["id"])["acknowledged"] == [PostKey(42, 1), PostKey(42, 3)]
    assert store.consume_restart(run["id"]) is True
    assert store.consume_restart(run["id"]) is False
    store.close()
    reopened = Store(path)
    assert reopened.consume_restart(run["id"]) is False
    reopened.close()


def test_identity_mismatch_is_atomic_and_does_not_clear_restriction(store):
    user, run = bound_run(store)
    store.restrict("rate_limited", 1000, 120)
    other = Identity(8, "another")
    with pytest.raises(ReaderError, match="identity_mismatch"):
        store.bind_identity(other)
    with pytest.raises(ReaderError, match="identity_mismatch"):
        store.record(run["id"], other, Evidence("observed", 1001, 1, (1,)))
    assert store.identity() == user
    assert store.export_events() == []
    assert store.restriction(1001)["reason"] == "rate_limited"


def test_identity_username_rename_keeps_numeric_binding(store):
    user, _ = bound_run(store)
    store.bind_identity(Identity(user.user_id, "new_name"))
    assert store.identity().username == "new_name"


def test_run_and_queue_survive_restart_without_implicit_resume(tmp_path):
    path = tmp_path / "reader.sqlite3"
    store = Store(path)
    _, run = bound_run(store)
    assert run["deadline"] == 2200
    assert run["active_seconds"] == run["restart_count"] == 0
    store.set_queue(run["id"], [Topic(42, 2, 10), Topic(41, 1, 3)])
    store.checkpoint(run["id"], 42, 4, "partial")
    store.update_run(run["id"], state="resting", active_seconds=12.5)
    store.close()
    reopened = Store(path)
    reopened.interrupt_unfinished(1001)
    saved = reopened.latest_run()
    assert saved["id"] == run["id"]
    assert saved["state"] == "interrupted"
    assert saved["deadline"] == 2200
    assert saved["active_seconds"] == 12.5
    assert reopened.queue(run["id"]) == [
        {"topic_id": 42, "category_id": 2, "posts_count": 10,
         "next_post": 4, "state": "partial"},
        {"topic_id": 41, "category_id": 1, "posts_count": 3,
         "next_post": 1, "state": "queued"},
    ]
    reopened.close()


def test_diagnostic_runs_and_completed_runs_are_distinct(store):
    run = store.create_run("diagnosing", RunOptions(), 1000)
    assert run["mode"] == run["state"] == "diagnosing"
    store.update_run(run["id"], state="completed")
    store.interrupt_unfinished(1001)
    assert store.run(run["id"])["state"] == "completed"


def test_unknown_updates_and_invalid_queues_are_rejected(store):
    _, run = bound_run(store)
    for changes in [{"deadline": 99999}, {"options": {}}, {"state": "made_up"},
                    {"active_seconds": -1}, {"reason": "Cookie: secret"}]:
        with pytest.raises((ValueError, ReaderError)):
            store.update_run(run["id"], **changes)
    with pytest.raises((ValueError, ReaderError)):
        store.set_queue(run["id"], [Topic(1, 1, 1)] * 101)
    with pytest.raises((ValueError, ReaderError)):
        store.set_queue(run["id"], [Topic(1, 1, 1), Topic(1, 2, 3)])
    with pytest.raises(ReaderError):
        store.checkpoint(run["id"], 999, 1, "partial")


def test_exact_sets_are_independent_and_scoped_to_run_topic(store):
    user, run = bound_run(store)
    store.record(run["id"], user, Evidence("observed", 1001, 42, (1, 2, 3)))
    store.record(run["id"], user, Evidence("acknowledged", 1002, 42, (1, 3, 3)))
    store.record(run["id"], user, Evidence("uncertain", 1003, 42, (2,)))
    store.record(run["id"], user, Evidence("acknowledged", 1004, 43, (9,)))
    sets = store.post_sets(run["id"], 42)
    assert sets == {
        "observed": [PostKey(42, 1), PostKey(42, 2), PostKey(42, 3)],
        "acknowledged": [PostKey(42, 1), PostKey(42, 3)],
        "uncertain": [PostKey(42, 2)],
    }
    other = store.create_run("reading", RunOptions(), 1005)
    assert store.post_sets(other["id"]) == {k: [] for k in sets}


def test_record_rejects_raw_dictionary_and_export_is_allowlisted(store):
    user, run = bound_run(store)
    with pytest.raises((ValueError, ReaderError, TypeError)):
        store.record(run["id"], user, {"kind": "observed", "cookie": "secret"})
    store.record(run["id"], user, Evidence("observed", 1001, 42, (1,)))
    event, = store.export_events()
    allowed = {"run_id", "kind", "at", "topic_id", "post_numbers", "status",
               "reason", "wait_seconds", "visibility", "duration_ms"}
    assert set(event) <= allowed
    assert "reader" not in str(event)
    assert "user_id" not in event and "origin" not in event


def test_evidence_subclass_extra_fields_never_persist_or_export(tmp_path):
    @dataclass(frozen=True)
    class ExtendedEvidence(Evidence):
        cookie: str = "SYNTHETIC_SECRET"

    path = tmp_path / "reader.sqlite3"
    store = Store(path)
    try:
        user, run = bound_run(store)
        store.record(run["id"], user, ExtendedEvidence("observed", 1001, 42, (1,)))
        with sqlite3.connect(path) as database:
            payload = database.execute("SELECT payload FROM events").fetchone()[0]
        assert "cookie" not in json.loads(payload)
        assert "SYNTHETIC_SECRET" not in payload
        assert "cookie" not in store.export_events()[0]
    finally:
        store.close()


def test_export_scrubs_unknown_fields_from_existing_event_payloads(tmp_path):
    path = tmp_path / "reader.sqlite3"
    store = Store(path)
    try:
        user, run = bound_run(store)
        store.record(run["id"], user, Evidence("observed", 1001, 42, (1,)))
        with sqlite3.connect(path) as database:
            row_id, payload = database.execute("SELECT id, payload FROM events").fetchone()
            value = json.loads(payload)
            value.update(cookie="SYNTHETIC_SECRET", user_id=7, origin="https://linux.do",
                         run_id="spoofed")
            database.execute("UPDATE events SET payload = ? WHERE id = ?",
                             (json.dumps(value), row_id))
        exported, = store.export_events()
        assert exported["run_id"] == run["id"]
        assert not {"cookie", "user_id", "origin"} & exported.keys()
        assert "SYNTHETIC_SECRET" not in json.dumps(exported)
    finally:
        store.close()


def test_unknown_wait_needs_explicit_clearance_and_persists(tmp_path):
    path = tmp_path / "reader.sqlite3"
    store = Store(path)
    store.restrict("challenge", 1000)
    store.close()
    reopened = Store(path)
    assert reopened.restriction(2000)["until"] is None
    with pytest.raises(ReaderError):
        reopened.clear_restriction(2000, explicit=False)
    reopened.clear_restriction(2000, explicit=True)
    assert reopened.restriction(2000) is None
    reopened.close()


def test_wait_cannot_be_cleared_early_or_after_clock_rollback(tmp_path):
    path = tmp_path / "reader.sqlite3"
    store = Store(path)
    store.restrict("rate_limited", 1000, 120)
    with pytest.raises(ReaderError):
        store.clear_restriction(1119, explicit=True)
    store.restriction(1200)
    store.close()
    reopened = Store(path)
    with pytest.raises(ReaderError, match="clock_rollback"):
        reopened.clear_restriction(1150, explicit=True)
    assert reopened.restriction(1150) is not None
    reopened.clear_restriction(1200, explicit=True)
    assert reopened.restriction(1200) is None
    reopened.close()


def test_shorter_or_unknown_restriction_cannot_erase_longer_wait(store):
    store.restrict("rate_limited", 1000, 300)
    store.restrict("rate_limited", 1001, 10)
    assert store.restriction(1002)["until"] == 1300
    store.restrict("challenge", 1003)
    assert store.restriction(1004)["until"] is None
    with pytest.raises(ReaderError):
        store.clear_restriction(1100, explicit=True)


def test_daily_usage_uses_shanghai_and_persisted_clock_highwater(tmp_path):
    path = tmp_path / "reader.sqlite3"
    day1 = datetime(2026, 1, 1, 15, 59, tzinfo=timezone.utc).timestamp()
    day2 = day1 + 120
    store = Store(path)
    store.add_active(20, day1)
    assert store.active_today(day1) == 20
    assert store.active_today(day2) == 0
    store.add_active(30, day2)
    store.close()
    reopened = Store(path)
    assert reopened.active_today(day1) == 30
    reopened.add_active(10, day1)
    assert reopened.active_today(day2) == 40
    reopened.close()


def test_summary_keeps_two_valid_allowlisted_snapshots(store):
    bound_run(store)
    for at in (1001, 1002, 1003):
        store.save_summary({"user_id": 7, "origin": "https://linux.do",
                            "fetched_at": at, "window": "lifetime",
                            "metrics": {"posts_read_count": at, "topics_entered": True,
                                        "time_read": -1, "secret": "cookie"},
                            "cookie": "secret"})
    summaries = store.summaries()
    assert [s["fetched_at"] for s in summaries] == [1002, 1003]
    assert summaries[-1]["metrics"] == {"posts_read_count": 1003}
    assert set(summaries[-1]) == {"user_id", "origin", "fetched_at", "window", "metrics"}
    with pytest.raises(ReaderError):
        store.save_summary({"user_id": 8, "origin": "https://linux.do",
                            "fetched_at": 1004, "window": "lifetime", "metrics": {}})


def test_events_keep_at_most_fourteen_days_and_ten_thousand_rows(store):
    user, run = bound_run(store)
    store.record(run["id"], user, Evidence("observed", 1001, 1, (1,)))
    now = 1002 + 14 * 86400
    store.record(run["id"], user, Evidence("observed", now, 2, (1,)))
    assert len(store.export_events()) == 1
    for index in range(10005):
        store.record(run["id"], user, Evidence("visibility", now + index,
                                             visibility="visible"))
    assert len(store.export_events()) == 10000
    assert store.post_sets(run["id"])["observed"] == [PostKey(1, 1), PostKey(2, 1)]


def test_restart_consumption_is_atomic_between_threads(store):
    _, run = bound_run(store)
    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(lambda _: store.consume_restart(run["id"]), range(16)))
    assert outcomes.count(True) == 1


def test_restart_consumption_is_atomic_between_connections(tmp_path):
    path = tmp_path / "reader.sqlite3"
    first, second = Store(path), Store(path)
    _, run = bound_run(first)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(instance.consume_restart, run["id"])
                       for instance in (first, second)]
        assert sorted(future.result() for future in futures) == [False, True]
    finally:
        first.close()
        second.close()


def test_unknown_wait_clearance_persists_user_intent_only(tmp_path):
    path = tmp_path / "reader.sqlite3"
    store = Store(path)
    store.restrict("challenge", 1000)
    store.clear_restriction(1001, explicit=True)
    store.close()
    with sqlite3.connect(path) as database:
        row = database.execute("SELECT value FROM metadata "
                               "WHERE key = 'restriction_clear_intent'").fetchone()
    assert json.loads(row[0]) == {"at": 1001, "explicit": True, "unknown_wait": True}


def test_run_active_usage_never_decreases(store):
    _, run = bound_run(store)
    store.update_run(run["id"], active_seconds=30)
    with pytest.raises(ReaderError):
        store.update_run(run["id"], active_seconds=29)
    assert store.run(run["id"])["active_seconds"] == 30
