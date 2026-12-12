import asyncio
import sqlite3
import time

import pytest

from daily_checkin.reader import runner
from daily_checkin.reader.locking import ProfileLock
from daily_checkin.reader.models import Identity, ReaderError, RunOptions
from daily_checkin.reader.runner import run_once
from daily_checkin.reader.storage import Store

from .fakes import FakeBrowser, FakeClock, eventually


def never_browser(*args, **kwargs):
    raise AssertionError("Browser construction must remain gated")


def bind_account(data_dir):
    store = Store(data_dir / "reader.sqlite3")
    store.bind_identity(Identity(7, "reader"))
    store.close()


async def test_disabled_activation_is_passive(tmp_path):
    data_dir = tmp_path / "not-created"
    result = await run_once(data_dir, trigger_id="boot:disabled", browser_factory=never_browser)
    assert result == {"status": "skipped", "reason": "disabled", "run_id": None}
    assert not data_dir.exists()


@pytest.mark.parametrize("trigger_id", ["", "x" * 129, "has space", "bad\nline", "中文"])
async def test_invalid_activation_does_not_touch_data(tmp_path, trigger_id):
    data_dir = tmp_path / "not-created"
    result = await run_once(data_dir, trigger_id=trigger_id, enabled=True)
    assert result == {"status": "failed", "reason": "invalid_request", "run_id": None}
    assert not data_dir.exists()


async def test_busy_profile_is_skipped_without_queue_or_database(tmp_path):
    with ProfileLock(tmp_path / "profile.lock"):
        result = await run_once(
            tmp_path, trigger_id="boot:busy", enabled=True, browser_factory=never_browser
        )
    assert result == {"status": "skipped", "reason": "profile_locked", "run_id": None}
    assert not (tmp_path / "reader.sqlite3").exists()


@pytest.mark.parametrize(
    ("gate", "reason"),
    [("identity", "identity_unknown"), ("restriction", "cooldown_active"),
     ("budget", "daily_budget")],
)
async def test_preflight_limits_never_construct_browser(tmp_path, gate, reason):
    store = Store(tmp_path / "reader.sqlite3")
    if gate != "identity":
        store.bind_identity(Identity(7, "reader"))
    if gate == "restriction":
        store.restrict("rate_limited", time.time(), 120)
    if gate == "budget":
        store.add_active(3600, time.time())
    store.close()
    result = await run_once(
        tmp_path, trigger_id="boot:gated", enabled=True, browser_factory=never_browser
    )
    assert result == {"status": "skipped", "reason": reason, "run_id": None}
    assert not (tmp_path / "browser-profile").exists()
    store = Store(tmp_path / "reader.sqlite3")
    try:
        assert store.latest_run() is None
        if gate == "restriction":
            assert store.restriction(time.time())["reason"] == "rate_limited"
        if gate == "budget":
            assert store.active_today(time.time()) == 3600
    finally:
        store.close()


async def test_failed_attempt_stays_claimed_across_new_invocations(tmp_path):
    bind_account(tmp_path)
    calls = []

    def broken_browser(*args, **kwargs):
        calls.append(True)
        raise RuntimeError("private_exception_message")

    first = await run_once(
        tmp_path, trigger_id="boot:only-once", enabled=True, browser_factory=broken_browser
    )
    second = await run_once(
        tmp_path, trigger_id="boot:only-once", enabled=True, browser_factory=broken_browser
    )
    assert first == {"status": "failed", "reason": "internal_error", "run_id": None}
    assert second == {"status": "skipped", "reason": "duplicate_trigger", "run_id": None}
    assert calls == [True]


@pytest.mark.parametrize("gate", ["duplicate", "budget", "restriction"])
async def test_skipped_activation_marks_abandoned_run_interrupted(tmp_path, gate):
    now = time.time()
    store = Store(tmp_path / "reader.sqlite3")
    store.bind_identity(Identity(7, "reader"))
    abandoned = store.create_run("reading", RunOptions(), now)
    if gate == "duplicate":
        store.register_trigger("boot:abandoned", now)
    elif gate == "budget":
        store.add_active(3600, now)
    else:
        store.restrict("rate_limited", now, 60)
    store.close()

    result = await run_once(
        tmp_path, trigger_id="boot:abandoned", enabled=True, browser_factory=never_browser,
    )
    assert result["status"] == "skipped"
    store = Store(tmp_path / "reader.sqlite3")
    try:
        saved = store.latest_run()
        assert saved["id"] == abandoned["id"]
        assert saved["state"] == saved["reason"] == "interrupted"
        assert saved["deadline"] == abandoned["deadline"]
    finally:
        store.close()


async def test_one_shot_waits_for_reading_then_closes_without_overwriting_success(tmp_path):
    bind_account(tmp_path)
    browser = FakeBrowser()
    browser.bottom = browser.complete = True
    entered = asyncio.Event()
    release = asyncio.Event()
    snapshot = browser.snapshot

    async def delayed_snapshot():
        entered.set()
        await release.wait()
        return await snapshot()

    browser.snapshot = delayed_snapshot
    task = asyncio.create_task(run_once(
        tmp_path, trigger_id="boot:finite", enabled=True,
        browser_factory=lambda *args, **kwargs: browser,
    ))
    await asyncio.wait_for(entered.wait(), 1)
    assert not task.done()
    release.set()
    result = await asyncio.wait_for(task, 1)
    assert result["status"] == "completed"
    assert result["reason"] == "queue_empty"
    assert result["run_id"]
    assert set(result) == {"status", "reason", "run_id"}
    assert browser.calls[-1] == "close"
    assert not browser.is_open
    with ProfileLock(tmp_path / "profile.lock"):
        store = Store(tmp_path / "reader.sqlite3")
        try:
            saved = store.latest_run()
            assert saved["id"] == result["run_id"]
            assert saved["state"] == "completed"
            assert saved["reason"] == "queue_empty"
        finally:
            store.close()


@pytest.mark.parametrize("terminal", ["hidden", "missing_markers", "crashed"])
async def test_noncompleted_terminal_states_exit_without_retries(tmp_path, terminal):
    bind_account(tmp_path)
    browser = FakeBrowser()
    if terminal == "hidden":
        browser.visibility = "hidden"
        reason = "visibility_hidden"
    elif terminal == "missing_markers":
        browser.marker_supported = False
        reason = "marker_unsupported"
    else:
        browser.exited = True
        reason = "browser_disconnected"
    result = await asyncio.wait_for(run_once(
        tmp_path, trigger_id="boot:terminal", enabled=True,
        browser_factory=lambda *args, **kwargs: browser,
    ), 1)
    assert result["status"] == "failed"
    assert result["reason"] == reason
    assert browser.calls[-1] == "close"
    assert "restart" not in browser.calls


@pytest.mark.parametrize("user", [None, Identity(8, "different_reader")])
async def test_expired_or_changed_login_does_not_replace_bound_account(tmp_path, user):
    bind_account(tmp_path)
    browser = FakeBrowser()
    browser.user = user
    result = await run_once(
        tmp_path, trigger_id="boot:check-login", enabled=True,
        browser_factory=lambda *args, **kwargs: browser,
    )
    assert result == {
        "status": "failed",
        "reason": "identity_unknown" if user is None else "identity_mismatch",
        "run_id": None,
    }
    assert browser.calls == ["login", "identity", "close"]
    store = Store(tmp_path / "reader.sqlite3")
    try:
        assert store.identity() == Identity(7, "reader")
        assert store.latest_run() is None
    finally:
        store.close()


@pytest.mark.parametrize("advance_monotonic", [False, True])
async def test_wall_deadline_after_clock_jump_prevents_more_reading(tmp_path, advance_monotonic):
    bind_account(tmp_path)
    clock = FakeClock()
    browser = FakeBrowser(clock)
    snapshot = browser.snapshot

    async def resumed_snapshot():
        # Linux monotonic time can exclude suspend while the wall deadline expires.
        if advance_monotonic:
            clock.advance(30)
        else:
            clock.now += 30
        return await snapshot()

    browser.snapshot = resumed_snapshot
    result = await run_once(
        tmp_path, trigger_id="resume:expired", enabled=True,
        options=RunOptions(max_run_seconds=10),
        browser_factory=lambda *args, **kwargs: browser,
        clock=clock.time, monotonic=clock.monotonic,
    )
    assert result["status"] == "completed"
    assert result["reason"] == "deadline"
    assert "scroll" not in browser.calls
    assert "restart" not in browser.calls
    assert browser.calls[-1] == "close"
    if not advance_monotonic:
        store = Store(tmp_path / "reader.sqlite3")
        try:
            assert store.active_today(clock.time()) < 1
        finally:
            store.close()


async def test_clock_rollback_before_start_does_not_extend_run_limit(tmp_path):
    clock = FakeClock()
    store = Store(tmp_path / "reader.sqlite3")
    store.bind_identity(Identity(7, "reader"))
    store.create_run("reading", RunOptions(), clock.time())
    store.close()
    clock.now -= 300
    browser = FakeBrowser(clock)
    browser.snapshot_clock_advance = 11
    result = await asyncio.wait_for(run_once(
        tmp_path, trigger_id="boot:clock-rollback", enabled=True,
        options=RunOptions(max_run_seconds=10),
        browser_factory=lambda *args, **kwargs: browser,
        clock=clock.time, monotonic=clock.monotonic,
    ), 1)
    assert result["status"] == "completed"
    assert result["reason"] == "deadline"
    assert browser.calls.count("snapshot") == 1
    assert "scroll" not in browser.calls
    assert browser.calls[-1] == "close"


async def test_cancellation_waits_for_close_and_releases_profile(tmp_path):
    bind_account(tmp_path)
    browser = FakeBrowser()
    closing = asyncio.Event()
    release = asyncio.Event()
    close = browser.close

    async def delayed_close():
        closing.set()
        await release.wait()
        await close()

    browser.close = delayed_close
    task = asyncio.create_task(run_once(
        tmp_path, trigger_id="boot:cancelled", enabled=True,
        browser_factory=lambda *args, **kwargs: browser,
    ))
    await eventually(lambda: "snapshot" in browser.calls)
    task.cancel()
    await asyncio.wait_for(closing.wait(), 1)
    with pytest.raises(ReaderError, match="profile_locked"):
        ProfileLock(tmp_path / "profile.lock").acquire()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert browser.calls[-1] == "close"
    with ProfileLock(tmp_path / "profile.lock"):
        store = Store(tmp_path / "reader.sqlite3")
        try:
            assert store.latest_run()["state"] == "interrupted"
        finally:
            store.close()
    duplicate = await run_once(
        tmp_path, trigger_id="boot:cancelled", enabled=True, browser_factory=never_browser
    )
    assert duplicate["reason"] == "duplicate_trigger"


async def test_database_failure_never_reports_success_or_opens_browser(tmp_path, monkeypatch):
    def unavailable_store(path):
        raise sqlite3.OperationalError("private_database_details")

    monkeypatch.setattr(runner, "Store", unavailable_store)
    result = await run_once(
        tmp_path, trigger_id="boot:database-failure", enabled=True,
        browser_factory=never_browser,
    )
    assert result == {"status": "failed", "reason": "internal_error", "run_id": None}
    with ProfileLock(tmp_path / "profile.lock"):
        pass


async def test_database_failure_during_reading_still_closes_browser(tmp_path, monkeypatch):
    bind_account(tmp_path)
    unavailable = False

    class FailingStore(Store):
        def update_run(self, *args, **kwargs):
            if unavailable:
                raise sqlite3.OperationalError("private_database_failure")
            return super().update_run(*args, **kwargs)

    monkeypatch.setattr(runner, "Store", FailingStore)
    browser = FakeBrowser()
    snapshot = browser.snapshot

    async def disk_fails():
        nonlocal unavailable
        unavailable = True
        return await snapshot()

    browser.snapshot = disk_fails
    result = await asyncio.wait_for(run_once(
        tmp_path, trigger_id="boot:disk-fails", enabled=True,
        browser_factory=lambda *args, **kwargs: browser,
    ), 1)
    assert result["status"] == "failed"
    assert result["reason"] == "internal_error"
    assert browser.calls[-1] == "close"
    assert not browser.is_open
    with ProfileLock(tmp_path / "profile.lock"):
        pass
