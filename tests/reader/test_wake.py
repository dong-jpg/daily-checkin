import asyncio
from pathlib import Path

import pytest

from daily_checkin.reader.locking import ProfileLock
from daily_checkin.reader.models import ReaderError, RunOptions
from daily_checkin.reader.wake import watch_wakes

from .fakes import eventually


BOOT_ID = "668b56a7-2179-4d60-b229-524e12e4e0f9"


class ManualClock:
    def __init__(self):
        self.now = 1_800_000_000.0
        self.ticks = asyncio.Queue()
        self.sleep_calls = []

    def time(self):
        return self.now

    async def sleep(self, seconds):
        self.sleep_calls.append(seconds)
        self.now += await self.ticks.get()

    async def advance(self, elapsed):
        previous = len(self.sleep_calls)
        self.ticks.put_nowait(elapsed)
        await eventually(lambda: len(self.sleep_calls) > previous)


class Runner:
    def __init__(self, *, blocked=False):
        self.calls = []
        self.finished = 0
        self.cancelled = 0
        self.release = asyncio.Event()
        if not blocked:
            self.release.set()

    async def __call__(self, data_dir, **kwargs):
        self.calls.append((data_dir, kwargs))
        try:
            await self.release.wait()
            return {"status": "completed", "reason": "deadline", "run_id": "run-1"}
        except asyncio.CancelledError:
            self.cancelled += 1
            # Model asynchronous browser shutdown, not only task cancellation.
            await asyncio.sleep(0)
            raise
        finally:
            self.finished += 1


def watching(tmp_path, clock, runner, results, **kwargs):
    return asyncio.create_task(watch_wakes(
        tmp_path, enabled=True, boot_id=BOOT_ID, clock=clock.time,
        sleep=clock.sleep, runner=runner, on_result=results.append, **kwargs,
    ))


async def stop(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_disabled_has_no_boot_io_no_runner_and_no_directory(tmp_path, monkeypatch):
    def unexpected_boot_read():
        raise AssertionError("disabled watcher must perform no boot read")

    monkeypatch.setattr("daily_checkin.reader.wake._linux_boot_id", unexpected_boot_read)
    runner = Runner()
    results = []
    result = await watch_wakes(tmp_path / "unused", runner=runner, on_result=results.append)
    assert result == {
        "trigger_id": None, "status": "skipped", "reason": "disabled", "run_id": None,
    }
    assert results == [result]
    assert runner.calls == []
    assert not (tmp_path / "unused").exists()


async def test_boot_runs_once_and_normal_ticks_never_repeat(tmp_path):
    clock, runner, results = ManualClock(), Runner(), []
    task = watching(tmp_path, clock, runner, results)
    try:
        await eventually(lambda: len(runner.calls) == 1)
        assert runner.calls[0][1]["trigger_id"] == f"boot:{BOOT_ID}"
        for _ in range(8):
            await clock.advance(30)
        assert len(runner.calls) == 1
        assert results == [{"trigger_id": f"boot:{BOOT_ID}", "status": "completed",
                            "reason": "deadline", "run_id": "run-1"}]
        assert all(interval == 30 for interval in clock.sleep_calls)
    finally:
        await stop(task)


async def test_gap_starts_one_new_run_but_following_ticks_stay_quiet(tmp_path):
    clock, runner, results = ManualClock(), Runner(), []
    task = watching(tmp_path, clock, runner, results)
    try:
        await eventually(lambda: runner.finished == 1)
        await clock.advance(30)
        await clock.advance(600)
        await eventually(lambda: runner.finished == 2)
        trigger = runner.calls[1][1]["trigger_id"]
        assert trigger.startswith(f"resume:{BOOT_ID}:")
        assert len(trigger) <= 128
        for _ in range(4):
            await clock.advance(30)
        assert len(runner.calls) == 2
        assert [result["status"] for result in results] == ["completed", "completed"]
    finally:
        await stop(task)


async def test_running_reader_does_not_look_like_a_resume(tmp_path):
    clock, runner, results = ManualClock(), Runner(blocked=True), []
    task = watching(tmp_path, clock, runner, results)
    try:
        await eventually(lambda: len(runner.calls) == 1)
        # A long reading task must not block the sampling loop.
        for _ in range(8):
            await clock.advance(30)
        assert len(runner.calls) == 1
        assert results == []
        runner.release.set()
        await eventually(lambda: runner.finished == 1)
        await clock.advance(30)
        assert results[0]["status"] == "completed"
        assert len(runner.calls) == 1
    finally:
        await stop(task)


async def test_gap_while_running_is_skipped_and_never_queued(tmp_path):
    clock, runner, results = ManualClock(), Runner(blocked=True), []
    task = watching(tmp_path, clock, runner, results)
    try:
        await eventually(lambda: len(runner.calls) == 1)
        await clock.advance(600)
        assert len(runner.calls) == 1
        assert results[0]["status"] == "skipped"
        assert results[0]["reason"] == "busy"
        runner.release.set()
        await eventually(lambda: runner.finished == 1)
        for _ in range(4):
            await clock.advance(30)
        assert len(runner.calls) == 1
        # Only a later, independent gap offers another opportunity.
        await clock.advance(600)
        await eventually(lambda: len(runner.calls) == 2)
    finally:
        await stop(task)


async def test_cancel_waits_for_active_reader_cleanup(tmp_path):
    clock, runner, results = ManualClock(), Runner(blocked=True), []
    task = watching(tmp_path, clock, runner, results)
    await eventually(lambda: len(runner.calls) == 1)
    await stop(task)
    assert runner.cancelled == 1
    assert runner.finished == 1
    assert len(runner.calls) == 1


async def test_stop_before_next_poll_reports_the_already_completed_run_once(tmp_path):
    clock, runner, results = ManualClock(), Runner(), []
    task = watching(tmp_path, clock, runner, results)
    await eventually(lambda: runner.finished == 1)
    # No sampling tick has occurred yet, so the result is still pending.
    assert results == []
    await stop(task)
    assert results == [{"trigger_id": f"boot:{BOOT_ID}", "status": "completed",
                        "reason": "deadline", "run_id": "run-1"}]
    assert runner.cancelled == 0
    with ProfileLock(tmp_path / "wake.lock"):
        pass


async def test_callback_failure_during_shutdown_still_releases_watcher_lock(tmp_path):
    clock, runner = ManualClock(), Runner()

    def broken_report(result):
        raise RuntimeError("output unavailable")

    task = asyncio.create_task(watch_wakes(
        tmp_path, enabled=True, boot_id=BOOT_ID, clock=clock.time,
        sleep=clock.sleep, runner=runner, on_result=broken_report,
    ))
    await eventually(lambda: runner.finished == 1)
    task.cancel()
    with pytest.raises(RuntimeError, match="output unavailable"):
        await task
    assert runner.cancelled == 0
    assert runner.finished == 1
    with ProfileLock(tmp_path / "wake.lock"):
        pass


async def test_service_restart_reuses_boot_trigger_for_runner_deduplication(tmp_path):
    seen, calls, results = set(), [], []

    async def persistent_runner(data_dir, **kwargs):
        trigger = kwargs["trigger_id"]
        calls.append(trigger)
        if trigger in seen:
            return {"status": "skipped", "reason": "duplicate_trigger", "run_id": None}
        seen.add(trigger)
        return {"status": "completed", "reason": "deadline", "run_id": "run-1"}

    for invocation in range(2):
        clock = ManualClock()
        task = watching(tmp_path, clock, persistent_runner, results)
        try:
            await eventually(lambda: len(calls) == invocation + 1)
            await clock.advance(30)
        finally:
            await stop(task)
    assert calls == [f"boot:{BOOT_ID}", f"boot:{BOOT_ID}"]
    assert len(seen) == 1
    assert [result["reason"] for result in results] == ["deadline", "duplicate_trigger"]


async def test_second_observer_cannot_turn_one_resume_into_multiple_triggers(tmp_path):
    clock, runner, results = ManualClock(), Runner(), []
    task = watching(tmp_path, clock, runner, results)
    second_runner, second_results = Runner(), []
    try:
        await eventually(lambda: runner.finished == 1)
        # The watcher owns its own lock; an idle observer permits maintenance
        # and externally triggered run-once calls on the reading profile.
        with ProfileLock(tmp_path / "profile.lock"):
            second = await watch_wakes(
                tmp_path, enabled=True, boot_id=BOOT_ID, runner=second_runner,
                on_result=second_results.append,
            )
        assert second == {
            "trigger_id": None, "status": "skipped", "reason": "busy", "run_id": None,
        }
        assert second_results == [second]
        assert second_runner.calls == []
        await clock.advance(600)
        await eventually(lambda: runner.finished == 2)
    finally:
        await stop(task)
    # Cancellation closes the first reader before another observer may start.
    with ProfileLock(tmp_path / "wake.lock"):
        pass


async def test_watcher_lock_is_released_when_clock_fails(tmp_path):
    def broken_clock():
        raise RuntimeError("clock unavailable")

    with pytest.raises(RuntimeError, match="clock unavailable"):
        await watch_wakes(tmp_path, enabled=True, boot_id=BOOT_ID, clock=broken_clock)
    with ProfileLock(tmp_path / "wake.lock"):
        pass


async def test_result_callback_failure_releases_watcher_lock(tmp_path):
    clock, runner = ManualClock(), Runner()

    def broken_report(result):
        raise RuntimeError("output unavailable")

    task = asyncio.create_task(watch_wakes(
        tmp_path, enabled=True, boot_id=BOOT_ID, clock=clock.time,
        sleep=clock.sleep, runner=runner, on_result=broken_report,
    ))
    await eventually(lambda: runner.finished == 1)
    clock.ticks.put_nowait(30)
    with pytest.raises(RuntimeError, match="output unavailable"):
        await task
    with ProfileLock(tmp_path / "wake.lock"):
        pass


async def test_repeated_cancel_keeps_watcher_lock_until_reader_cleanup_finishes(tmp_path):
    clock, results = ManualClock(), []
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def finish_cleanup():
        cleaning.set()
        await release.wait()

    async def reader(data_dir, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            # Like run_once, cleanup withstands a second cancellation.
            cleanup = asyncio.create_task(finish_cleanup())
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            cleanup.result()

    task = watching(tmp_path, clock, reader, results)
    await entered.wait()
    task.cancel()
    await cleaning.wait()
    task.cancel()
    await asyncio.sleep(0)
    with pytest.raises(ReaderError, match="profile_locked"):
        ProfileLock(tmp_path / "wake.lock").acquire()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    with ProfileLock(tmp_path / "wake.lock"):
        pass


async def test_forwards_run_limits_and_browser_configuration(tmp_path):
    clock, runner, results = ManualClock(), Runner(), []
    options = RunOptions(max_run_seconds=300)
    executable = tmp_path / "chromium"
    task = watching(tmp_path, clock, runner, results, options=options,
                    channel="chromium", executable_path=executable, headless=True)
    try:
        await eventually(lambda: len(runner.calls) == 1)
        assert runner.calls == [(tmp_path, {
            "trigger_id": f"boot:{BOOT_ID}", "enabled": True, "options": options,
            "channel": "chromium", "executable_path": executable, "headless": True,
        })]
    finally:
        await stop(task)


async def test_runner_failure_is_reported_without_retry_or_exception_text(tmp_path):
    clock, results, calls = ManualClock(), [], []

    async def broken_runner(data_dir, **kwargs):
        calls.append(kwargs["trigger_id"])
        raise RuntimeError("secret-cookie-that-must-not-be-logged")

    task = watching(tmp_path, clock, broken_runner, results)
    try:
        await eventually(lambda: len(calls) == 1)
        for _ in range(4):
            await clock.advance(30)
        assert len(calls) == 1
        assert results == [{"trigger_id": f"boot:{BOOT_ID}", "status": "failed",
                            "reason": "internal_error", "run_id": None}]
    finally:
        await stop(task)


async def test_short_pause_and_clock_rollback_do_not_start_new_runs(tmp_path):
    clock, runner, results = ManualClock(), Runner(), []
    task = watching(tmp_path, clock, runner, results)
    try:
        await eventually(lambda: runner.finished == 1)
        for elapsed in (30, 119, -600, 30, 30):
            await clock.advance(elapsed)
        assert len(runner.calls) == 1
    finally:
        await stop(task)


@pytest.mark.parametrize("poll,gap", [(0, 120), (-1, 120), (30, 30), (120, 30),
                                      (float("nan"), 120), (30, float("inf")), (True, 120)])
async def test_invalid_timing_is_rejected_before_starting_reader(tmp_path, poll, gap):
    runner = Runner()
    with pytest.raises(ValueError, match="poll_interval"):
        await watch_wakes(tmp_path, enabled=True, runner=runner, boot_id=BOOT_ID,
                          poll_interval=poll, resume_gap=gap)
    assert runner.calls == []


@pytest.mark.parametrize("configuration", [
    {"enabled": "true"}, {"enabled": 1}, {"enabled": None},
    {"options": {"max_run_seconds": 300}},
    {"options": RunOptions(max_run_seconds=-1)},
    {"channel": "firefox"}, {"headless": "false"},
    {"executable_path": Path("relative-browser")}, {"executable_path": 123},
])
async def test_invalid_configuration_fails_before_lock_or_runner(tmp_path, configuration):
    runner = Runner()
    directory = tmp_path / "unused"
    settings = {"enabled": True, **configuration}
    with pytest.raises(ReaderError):
        await watch_wakes(directory, boot_id=BOOT_ID, runner=runner, **settings)
    assert runner.calls == []
    assert not directory.exists()


async def test_missing_linux_boot_id_fails_without_starting_reader(tmp_path, monkeypatch):
    def unavailable():
        raise ValueError("watch-wake requires a readable Linux boot ID")

    monkeypatch.setattr("daily_checkin.reader.wake._linux_boot_id", unavailable)
    runner = Runner()
    with pytest.raises(ValueError, match="Linux boot ID"):
        await watch_wakes(tmp_path, enabled=True, runner=runner)
    assert runner.calls == []


async def test_default_boot_id_is_read_once_and_reused(tmp_path, monkeypatch):
    clock, runner, results, reads = ManualClock(), Runner(), [], []

    def boot_id():
        reads.append(True)
        return BOOT_ID

    monkeypatch.setattr("daily_checkin.reader.wake._linux_boot_id", boot_id)
    task = asyncio.create_task(watch_wakes(
        tmp_path, enabled=True, runner=runner, clock=clock.time,
        sleep=clock.sleep, on_result=results.append,
    ))
    try:
        await eventually(lambda: runner.finished == 1)
        await clock.advance(600)
        await eventually(lambda: runner.finished == 2)
        assert reads == [True]
        assert runner.calls[0][1]["trigger_id"] == f"boot:{BOOT_ID}"
        assert runner.calls[1][1]["trigger_id"].startswith(f"resume:{BOOT_ID}:")
    finally:
        await stop(task)
