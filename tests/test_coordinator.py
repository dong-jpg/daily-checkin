import asyncio

import pytest

from linuxdo_reader.coordinator import Coordinator
from linuxdo_reader.models import Evidence, Identity, ReaderError, RunOptions
from linuxdo_reader.storage import Store

from fakes import FakeBrowser, FakeClock, eventually


@pytest.fixture
async def rig(tmp_path):
    clock = FakeClock()
    store = Store(tmp_path / "reader.sqlite3")
    browser = FakeBrowser(clock)
    coordinator = Coordinator(store, browser, clock=clock.time, monotonic=clock.monotonic)
    yield coordinator, browser, store, clock
    await coordinator.shutdown()
    store.close()


async def prepare(coordinator):
    await coordinator.command("login")
    await coordinator.command("bind")


async def start(coordinator, **options):
    await prepare(coordinator)
    await coordinator.command("start", {"options": {"dwell_seconds": 0.1, **options}})


def state(coordinator):
    return (coordinator.status()["run"] or {}).get("state")


async def test_startup_status_does_not_open_or_query_browser(rig):
    coordinator, browser, _, _ = rig
    assert coordinator.status()["browser_open"] is False
    assert browser.calls == []


async def test_diagnostics_never_scroll_or_poll_summary(rig):
    coordinator, browser, _, _ = rig
    await prepare(coordinator)
    await coordinator.command("diagnose")
    await browser.emit(browser.ack((1, 3)))
    assert coordinator.status()["counts"]["acknowledged"] == 2
    await coordinator.command("stop")
    assert "scroll" not in browser.calls
    assert "topics" not in browser.calls
    assert "summary" not in browser.calls
    assert "blank" not in browser.calls
    assert browser.sink is None


async def test_stop_detaches_document_and_prevents_delayed_scroll(rig):
    coordinator, browser, _, _ = rig
    await start(coordinator)
    await eventually(lambda: "snapshot" in browser.calls)
    await coordinator.command("stop")
    after = list(browser.calls)
    await asyncio.sleep(0.15)
    assert state(coordinator) == "stopped"
    assert after[-1] == "blank"
    assert browser.calls == after


async def test_stop_cancels_start_waiting_for_topic_list(rig):
    coordinator, browser, _, _ = rig
    await prepare(coordinator)
    browser.block_topics = asyncio.Event()
    starting = asyncio.create_task(coordinator.command("start"))
    await eventually(lambda: "topics" in browser.calls)
    await asyncio.wait_for(coordinator.command("stop"), 0.5)
    browser.block_topics.set()
    await starting
    assert not any(isinstance(call, tuple) and call[0] == "topic" for call in browser.calls)
    assert state(coordinator) == "stopped"


async def test_blank_failure_never_reports_fully_stopped(rig):
    coordinator, browser, _, _ = rig
    await start(coordinator)
    browser.fail_blank = True
    await coordinator.command("stop")
    assert state(coordinator) == "needs_user"
    assert coordinator.status()["run"]["reason"] == "manual_close_required"
    assert "restart" not in browser.calls


async def test_exact_evidence_sets_and_late_callback_fence(rig):
    coordinator, browser, store, _ = rig
    await start(coordinator)
    sink = browser.sink
    await browser.emit(browser.ack((1, 3)))
    run_id = coordinator.status()["run"]["id"]
    assert [key.post_number for key in store.post_sets(run_id)["acknowledged"]] == [1, 3]
    await coordinator.command("stop")
    await coordinator.command("start")
    await sink(browser.ack((99,)))
    assert coordinator.status()["counts"]["acknowledged"] == 0


@pytest.mark.parametrize(
    "action",
    [
        "login",
        "bind",
        "diagnose",
        "start",
        "resume",
        "refresh_summary",
        "diagnostic_refresh",
        "diagnostic_new_tab",
        "diagnostic_restart",
        "recheck",
    ],
)
async def test_cooldown_gates_every_site_access(rig, action):
    coordinator, browser, store, clock = rig
    store.restrict("rate_limited", clock.time(), 120)
    with pytest.raises(ReaderError):
        await coordinator.command(action)
    assert browser.calls == []


async def test_restriction_halts_reading_before_next_scroll(rig):
    coordinator, browser, store, clock = rig
    await start(coordinator)
    await browser.emit(
        Evidence("restriction", clock.time(), status=429, reason="rate_limited", wait_seconds=60)
    )
    await eventually(lambda: state(coordinator) == "cooldown")
    calls = list(browser.calls)
    await asyncio.sleep(0.15)
    assert browser.calls == calls
    assert store.restriction(clock.time())["until"] == clock.time() + 60


async def test_recheck_does_not_automatically_resume(rig):
    coordinator, browser, store, clock = rig
    await start(coordinator)
    await browser.emit(
        Evidence("restriction", clock.time(), status=429, reason="rate_limited", wait_seconds=1)
    )
    clock.advance(2)
    await coordinator.command("recheck")
    assert store.restriction(clock.time()) is None
    assert state(coordinator) == "paused"
    before = browser.calls.count("scroll")
    await asyncio.sleep(0.15)
    assert browser.calls.count("scroll") == before


async def test_hidden_page_pauses_and_visibility_does_not_auto_resume(rig):
    coordinator, browser, _, _ = rig
    browser.visibility = "hidden"
    await start(coordinator)
    await eventually(lambda: state(coordinator) == "paused")
    browser.visibility = "visible"
    await asyncio.sleep(0.1)
    assert "scroll" not in browser.calls


async def test_identity_change_pauses_before_scroll(rig):
    coordinator, browser, _, _ = rig
    await start(coordinator)
    browser.user = Identity(8, "other")
    await eventually(lambda: state(coordinator) == "needs_user")
    assert coordinator.status()["run"]["reason"] == "identity_mismatch"
    assert "scroll" not in browser.calls


async def test_missing_markers_are_not_read_success(rig):
    coordinator, browser, _, _ = rig
    browser.marker_supported = False
    browser.bottom = True
    browser.complete = True
    await start(coordinator)
    await eventually(lambda: state(coordinator) == "uncertain")
    assert coordinator.status()["run"]["reason"] == "marker_unsupported"


async def test_already_read_topic_can_finish_without_new_credit(rig):
    coordinator, browser, store, _ = rig
    browser.bottom = True
    browser.complete = True
    browser.visible = (1, 3)
    await start(coordinator)
    await eventually(lambda: state(coordinator) == "completed")
    assert coordinator.status()["counts"]["acknowledged"] == 0
    assert coordinator.status()["account_delta"] is None
    assert store.queue(coordinator.status()["run"]["id"])[0]["state"] == "completed"


async def test_unconfirmed_unread_times_out_instead_of_restart(rig):
    coordinator, browser, _, _ = rig
    browser.unread = (1,)
    browser.snapshot_clock_advance = 16
    await start(coordinator)
    await eventually(lambda: state(coordinator) == "uncertain")
    assert coordinator.status()["counts"]["uncertain"] == 1
    assert "restart" not in browser.calls


async def test_rest_preserves_deadline_and_stop_wins(rig):
    coordinator, browser, _, clock = rig
    browser.snapshot_clock_advance = 2
    await start(coordinator, rest_after_seconds=1, rest_seconds=10)
    await eventually(lambda: state(coordinator) == "resting")
    deadline = coordinator.status()["run"]["deadline"]
    assert browser.calls[-1] == "blank"
    await coordinator.command("stop")
    clock.advance(20)
    await asyncio.sleep(0.15)
    assert state(coordinator) == "stopped"
    assert coordinator.status()["run"]["deadline"] == deadline


async def test_resume_does_not_reset_run_deadline(rig):
    coordinator, browser, _, clock = rig
    await start(coordinator, max_run_seconds=5)
    await coordinator.command("pause")
    saved = coordinator.status()["run"]
    clock.advance(6)
    with pytest.raises(ReaderError):
        await coordinator.command("resume")
    assert coordinator.status()["run"]["deadline"] == saved["deadline"]
    assert "restart" not in browser.calls


async def test_daily_budget_prevents_new_browser_access(rig):
    coordinator, browser, store, clock = rig
    store.bind_identity(browser.user)
    store.add_active(3600, clock.time())
    with pytest.raises(ReaderError) as error:
        await coordinator.command("start")
    assert error.value.code == "daily_budget"
    assert browser.calls == []


async def test_only_confirmed_process_exit_can_recover_once(rig):
    coordinator, browser, store, _ = rig
    browser.exited = True
    await start(coordinator)
    await eventually(lambda: "restart" in browser.calls)
    run_id = coordinator.status()["run"]["id"]
    assert store.run(run_id)["restart_count"] == 1
    browser.exited = True
    await eventually(lambda: state(coordinator) == "needs_user")
    assert browser.calls.count("restart") == 1


async def test_failed_restart_budget_stays_consumed(rig):
    coordinator, browser, store, _ = rig
    browser.exited = True
    browser.fail_restart = True
    await start(coordinator)
    await eventually(lambda: state(coordinator) == "needs_user")
    assert store.run(coordinator.status()["run"]["id"])["restart_count"] == 1
    assert coordinator.status()["run"]["reason"] == "recovery_failed"


async def test_summary_refresh_is_throttled_and_status_does_not_poll(rig):
    coordinator, browser, _, clock = rig
    await prepare(coordinator)
    await coordinator.command("refresh_summary")
    for _ in range(3):
        coordinator.status()
    with pytest.raises(ReaderError) as error:
        await coordinator.command("refresh_summary")
    assert error.value.code == "summary_throttled"
    assert browser.calls.count("summary") == 1
    clock.advance(61)
    await coordinator.command("refresh_summary")
    assert coordinator.status()["account_delta"]["metrics"]["posts_read_count"] == 0


async def test_app_restart_marks_interrupted_without_browser_access(tmp_path):
    clock = FakeClock()
    store = Store(tmp_path / "reader.sqlite3")
    store.bind_identity(Identity(7, "reader"))
    run = store.create_run("reading", RunOptions(), clock.time())
    store.restrict("rate_limited", clock.time(), 100)
    browser = FakeBrowser(clock)
    coordinator = Coordinator(store, browser, clock=clock.time, monotonic=clock.monotonic)
    assert coordinator.status()["run"]["id"] == run["id"]
    assert state(coordinator) == "interrupted"
    assert browser.calls == []
    assert coordinator.status()["restriction"] is not None
    await coordinator.shutdown()
    store.close()


async def test_shutdown_preserves_finished_run_result(rig):
    coordinator, _, store, _ = rig
    await start(coordinator)
    await coordinator.command("stop")
    run_id = coordinator.status()["run"]["id"]
    await coordinator.shutdown()
    assert store.run(run_id)["state"] == "stopped"
    assert store.run(run_id)["reason"] == "user_stop"


async def test_topic_loading_cannot_outlive_run_deadline(rig):
    coordinator, browser, _, _ = rig
    await prepare(coordinator)
    browser.block_topics = asyncio.Event()
    with pytest.raises(ReaderError) as error:
        await asyncio.wait_for(
            coordinator.command("start", {"options": {"max_run_seconds": 1}}), 1.5
        )
    assert error.value.code == "deadline"
    assert state(coordinator) == "completed"


async def test_unsupported_response_does_not_cycle_live_browser(rig):
    coordinator, browser, _, clock = rig
    await start(coordinator)
    await browser.emit(Evidence("uncertain", clock.time(), reason="response_unsupported"))
    assert state(coordinator) == "uncertain"
    assert "restart" not in browser.calls


async def test_numeric_option_payload_cannot_hide_boolean_limit(rig):
    coordinator, _, _, _ = rig
    await prepare(coordinator)
    with pytest.raises(ReaderError) as error:
        await coordinator.command("start", {"options": {"max_run_seconds": True}})
    assert error.value.code == "invalid_options"
