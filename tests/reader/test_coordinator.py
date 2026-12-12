import asyncio

import pytest

from daily_checkin.reader.coordinator import Coordinator
from daily_checkin.reader.models import Evidence, Identity, ReaderError, RunOptions, Topic
from daily_checkin.reader.storage import Store

from .fakes import FakeBrowser, FakeClock, eventually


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


async def test_wait_finished_and_no_recovery_policy(tmp_path):
    clock = FakeClock()
    store = Store(tmp_path / "reader.sqlite3")
    browser = FakeBrowser(clock)
    coordinator = Coordinator(
        store, browser, clock=clock.time, monotonic=clock.monotonic, allow_recovery=False
    )
    try:
        browser.exited = True
        await start(coordinator)
        finished = await asyncio.wait_for(coordinator.wait_finished(), timeout=1)
        assert finished["state"] == "needs_user"
        assert finished["reason"] == "browser_disconnected"
        assert finished["restart_count"] == 0
        assert "restart" not in browser.calls
        await coordinator.shutdown()
        assert store.latest_run()["reason"] == "browser_disconnected"
    finally:
        await coordinator.shutdown()
        store.close()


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
    assert browser.sink is not None
    await browser.emit(browser.ack((99,)))
    assert coordinator.status()["counts"]["acknowledged"] == 2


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


async def test_disconnected_browser_stop_requires_confirmed_document_removal(rig):
    coordinator, browser, _, _ = rig
    await start(coordinator)
    browser.is_open = False
    browser.fail_blank = True
    await coordinator.command("stop")
    assert state(coordinator) == "needs_user"
    assert coordinator.status()["run"]["reason"] == "manual_close_required"
    assert "blank" in browser.calls


async def test_disconnected_browser_cannot_enter_rest_without_cleanup(rig):
    coordinator, browser, _, _ = rig
    await start(coordinator)
    coordinator._task.cancel()
    await asyncio.gather(coordinator._task, return_exceptions=True)
    browser.is_open = False
    browser.fail_blank = True
    coordinator._since_rest = coordinator._options.rest_after_seconds
    with pytest.raises(RuntimeError, match="secret_cleanup_failure"):
        await asyncio.wait_for(
            coordinator._rest_if_due(coordinator._generation, reopen=False), timeout=0.1
        )
    assert state(coordinator) == "reading"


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
    await eventually(lambda: state(coordinator) == "cooldown")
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


async def test_resume_after_clock_rollback_retains_monotonic_deadline(rig):
    coordinator, browser, _, clock = rig
    await start(coordinator, max_run_seconds=10)
    await eventually(lambda: "snapshot" in browser.calls)
    clock.advance(6)
    await coordinator.command("pause")
    saved = coordinator.status()["run"]
    clock.now -= 120
    browser.snapshot_clock_advance = 5
    previous_scrolls = browser.calls.count("scroll")
    await coordinator.command("resume")
    finished = await asyncio.wait_for(coordinator.wait_finished(), 1)
    assert finished["state"] == "completed"
    assert finished["reason"] == "deadline"
    assert finished["deadline"] == saved["deadline"]
    assert browser.calls.count("scroll") == previous_scrolls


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
    await eventually(lambda: state(coordinator) == "uncertain")
    assert "restart" not in browser.calls


async def test_numeric_option_payload_cannot_hide_boolean_limit(rig):
    coordinator, _, _, _ = rig
    await prepare(coordinator)
    with pytest.raises(ReaderError) as error:
        await coordinator.command("start", {"options": {"max_run_seconds": True}})
    assert error.value.code == "invalid_options"


async def test_restriction_callback_inside_start_finishes_independent_cleanup(rig):
    coordinator, browser, store, clock = rig
    await prepare(coordinator)

    async def restricted_topics(options):
        # Mirror _call -> wait_for(browser operation) -> awaited response sink.
        await asyncio.wait_for(
            browser.emit(
                Evidence("restriction", clock.time(), reason="rate_limited", wait_seconds=60)
            ),
            timeout=1,
        )
        return []

    browser.topics = restricted_topics
    starting = asyncio.create_task(coordinator.command("start"))
    await eventually(lambda: store.restriction(clock.time()) is not None)
    await eventually(lambda: state(coordinator) == "cooldown")
    await asyncio.wait_for(starting, 0.5)
    assert "blank" in browser.calls
    assert "scroll" not in browser.calls


@pytest.mark.parametrize("action", ["start", "resume", "recheck", "refresh_summary"])
async def test_idle_restriction_sink_covers_identity_before_run_attachment(rig, action):
    coordinator, browser, store, clock = rig
    await start(coordinator)
    await coordinator.command("pause")
    clock.advance(61)

    async def restricted_identity():
        await browser.emit(
            Evidence("restriction", clock.time(), reason="rate_limited", wait_seconds=60)
        )
        return browser.user

    browser.identity = restricted_identity
    with pytest.raises(ReaderError):
        await coordinator.command(action)
    assert store.restriction(clock.time()) is not None
    assert state(coordinator) == "paused"


@pytest.mark.parametrize("action", ["start", "resume", "diagnose", "refresh_summary", "login"])
async def test_normal_commands_are_gated_until_stop_cleanup_finishes(rig, action):
    coordinator, browser, _, _ = rig
    await start(coordinator)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_blank():
        entered.set()
        await release.wait()

    browser.blank = blocked_blank
    stopping = asyncio.create_task(coordinator.command("stop"))
    await entered.wait()
    try:
        with pytest.raises(ReaderError) as error:
            await coordinator.command(action)
        assert error.value.code == "busy"
    finally:
        release.set()
        await stopping
    assert state(coordinator) == "stopped"


async def test_close_joins_cleanup_without_allowing_new_run(rig):
    coordinator, browser, _, _ = rig
    await start(coordinator)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_close():
        entered.set()
        await release.wait()
        browser.is_open = False

    browser.close = blocked_close
    closing = asyncio.create_task(coordinator.command("close"))
    await entered.wait()
    try:
        with pytest.raises(ReaderError) as error:
            await coordinator.command("start")
        assert error.value.code == "busy"
    finally:
        release.set()
        await closing
    assert state(coordinator) == "stopped"
    assert not browser.is_open


async def test_cancelled_stop_client_cannot_cancel_safety_cleanup(rig):
    coordinator, browser, _, _ = rig
    await start(coordinator)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_blank():
        entered.set()
        await release.wait()

    browser.blank = blocked_blank
    stopping = asyncio.create_task(coordinator.command("stop"))
    await entered.wait()
    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping
    release.set()
    await eventually(lambda: state(coordinator) == "stopped")


async def test_short_completed_topics_cannot_bypass_due_rest(rig):
    coordinator, browser, _, _ = rig
    browser.topic_list = [Topic(42, 1, 1), Topic(43, 1, 1), Topic(44, 1, 1)]
    browser.bottom = browser.complete = True
    browser.snapshot_clock_advance = 2
    await start(coordinator, rest_after_seconds=1, rest_seconds=10)
    await eventually(lambda: state(coordinator) == "resting")
    assert [call for call in browser.calls if isinstance(call, tuple)] == [("topic", 42, 1)]


async def test_bottom_settling_cannot_bypass_due_rest(rig):
    coordinator, browser, _, _ = rig
    browser.bottom = True
    browser.snapshot_clock_advance = 2
    await start(coordinator, rest_after_seconds=1, rest_seconds=10)
    await eventually(lambda: state(coordinator) == "resting")
    assert browser.calls[-1] == "blank"


async def test_detached_rest_does_not_age_pending_read_watchdog(rig):
    coordinator, browser, _, clock = rig
    browser.unread = (1,)
    browser.snapshot_clock_advance = 2
    await start(coordinator, rest_after_seconds=1, rest_seconds=60)
    await eventually(lambda: state(coordinator) == "resting")
    snapshots = browser.calls.count("snapshot")
    browser.snapshot_clock_advance = 0
    browser.unread = ()
    clock.advance(61)
    await eventually(lambda: browser.calls.count("snapshot") >= snapshots + 2)
    assert state(coordinator) == "reading"
    assert coordinator.status()["counts"]["uncertain"] == 1
    assert "restart" not in browser.calls


@pytest.mark.parametrize("recreate", [False, True])
async def test_resume_restores_exact_pending_subset_despite_optimistic_marker(rig, recreate):
    coordinator, browser, store, clock = rig
    browser.visible = (1, 2, 5, 8)
    browser.unread = (2, 5)
    await start(coordinator)
    await eventually(lambda: coordinator.status()["counts"]["observed"] == 4)
    await browser.emit(browser.ack((2,)))
    await coordinator.command("pause")
    run_id = coordinator.status()["run"]["id"]
    assert store.queue(run_id)[0]["next_post"] == 5
    browser.unread = ()
    browser.bottom = browser.complete = True
    if recreate:
        await coordinator.shutdown()
        coordinator = Coordinator(store, browser, clock=clock.time, monotonic=clock.monotonic)
    try:
        await coordinator.command("resume")
        await eventually(lambda: state(coordinator) in {"settling", "completed"})
        assert state(coordinator) == "settling"
        assert coordinator.status()["counts"]["uncertain"] == 1
        assert store.queue(run_id)[0]["state"] != "completed"
        await browser.emit(browser.ack((5,)))
        await eventually(lambda: state(coordinator) == "completed")
        assert coordinator.status()["counts"]["acknowledged"] == 2
        assert coordinator.status()["counts"]["uncertain"] == 0
    finally:
        if recreate:
            await coordinator.shutdown()


@pytest.mark.parametrize("action", ["refresh", "new_tab", "restart"])
async def test_manual_diagnostic_controls_work_during_passive_diagnosis(rig, action):
    coordinator, browser, _, _ = rig
    await prepare(coordinator)
    await coordinator.command("diagnose")
    run_id = coordinator.status()["run"]["id"]
    await coordinator.command("diagnostic_" + action)
    assert ("diagnostic", action) in browser.calls
    assert coordinator.status()["run"]["id"] == run_id
    assert state(coordinator) == "diagnosing"
    assert "topics" not in browser.calls
    assert "scroll" not in browser.calls
    assert "summary" not in browser.calls


async def test_passive_topic_snapshot_validates_adapter_not_login_or_binding(rig):
    coordinator, browser, _, _ = rig
    assert not coordinator.status()["adapter_validated"]
    await prepare(coordinator)
    assert not coordinator.status()["adapter_validated"]
    browser.marker_supported = False
    await coordinator.command("diagnose")
    await eventually(lambda: "snapshot" in browser.calls)
    assert not coordinator.status()["adapter_validated"]
    browser.marker_supported = True
    await eventually(lambda: coordinator.status()["adapter_validated"])
    await coordinator.command("stop")
    assert coordinator.status()["adapter_validated"]
    assert not any(isinstance(call, tuple) and call[0] == "topic" for call in browser.calls)
    assert "topics" not in browser.calls
    assert "scroll" not in browser.calls
    assert "summary" not in browser.calls
    assert "restart" not in browser.calls


@pytest.mark.parametrize("invalid", ["identity", "topic", "visibility", "posts"])
async def test_passive_preflight_requires_bound_visible_topic_contract(rig, invalid):
    coordinator, browser, _, _ = rig
    await prepare(coordinator)
    await coordinator.command("diagnose")
    if invalid == "identity":
        browser.user = Identity(8, "other")
    elif invalid == "topic":
        browser.topic_id = None
    elif invalid == "visibility":
        browser.visibility = "hidden"
    else:
        browser.visible = ()
    await eventually(lambda: "snapshot" in browser.calls)
    await asyncio.sleep(0.02)
    assert not coordinator.status()["adapter_validated"]


@pytest.mark.parametrize("unknown", [False, True])
async def test_passive_identity_loss_halts_and_fences_following_ack(rig, unknown):
    coordinator, browser, _, _ = rig
    await prepare(coordinator)
    await coordinator.command("diagnose")
    captured_sink = browser.sink
    browser.user = None if unknown else Identity(8, "other")
    await eventually(lambda: state(coordinator) == "needs_user")
    assert coordinator.status()["run"]["reason"] == (
        "identity_unknown" if unknown else "identity_mismatch"
    )
    await browser.emit(browser.ack((99,)))
    await captured_sink(browser.ack((98,)))
    assert coordinator.status()["counts"]["acknowledged"] == 0
    assert not coordinator.status()["adapter_validated"]
    assert not any(call in browser.calls for call in ("blank", "close", "scroll", "restart"))
    assert not any(isinstance(call, tuple) and call[0] == "topic" for call in browser.calls)


async def test_passive_snapshot_failure_does_not_keep_attributing_evidence(rig):
    coordinator, browser, _, _ = rig
    await prepare(coordinator)

    async def unsupported_snapshot():
        raise ReaderError("adapter_unsupported")

    browser.snapshot = unsupported_snapshot
    await coordinator.command("diagnose")
    await eventually(lambda: state(coordinator) == "needs_user")
    await browser.emit(browser.ack((99,)))
    assert coordinator.status()["counts"]["acknowledged"] == 0
    assert "blank" not in browser.calls and "close" not in browser.calls


async def test_manual_diagnostic_identity_mismatch_halts_passive_run_immediately(rig):
    coordinator, browser, _, _ = rig
    await prepare(coordinator)
    await coordinator.command("diagnose")

    async def change_account(_action):
        browser.user = Identity(8, "other")

    browser.diagnostic_action = change_account
    with pytest.raises(ReaderError, match="identity_mismatch"):
        await coordinator.command("diagnostic_refresh")
    await browser.emit(browser.ack((99,)))
    assert state(coordinator) == "needs_user"
    assert coordinator.status()["counts"]["acknowledged"] == 0
    assert "blank" not in browser.calls and "close" not in browser.calls


async def test_busy_command_does_not_halt_passive_diagnosis(rig):
    coordinator, browser, _, _ = rig
    await prepare(coordinator)
    await coordinator.command("diagnose")
    with pytest.raises(ReaderError, match="busy"):
        await coordinator.command("start")
    assert state(coordinator) == "diagnosing"
    assert "blank" not in browser.calls


async def test_passive_snapshot_records_exact_evidence_once_and_subtracts_ack(rig):
    coordinator, browser, store, _ = rig
    browser.visible, browser.unread = (1, 2, 5), (2, 5)
    await prepare(coordinator)
    await coordinator.command("diagnose")
    await eventually(lambda: coordinator.status()["counts"]["observed"] == 3)
    assert coordinator.status()["counts"] == {
        "observed": 3, "acknowledged": 0, "uncertain": 2,
    }
    first_events = store.export_events()
    assert [event["kind"] for event in first_events] == ["visibility", "observed", "uncertain"]
    snapshots = browser.calls.count("snapshot")
    await eventually(lambda: browser.calls.count("snapshot") >= snapshots + 2)
    assert store.export_events() == first_events
    await browser.emit(browser.ack((2,)))
    assert coordinator.status()["counts"]["uncertain"] == 1
    browser.unread = ()
    snapshots = browser.calls.count("snapshot")
    await eventually(lambda: browser.calls.count("snapshot") > snapshots)
    assert coordinator.status()["counts"]["uncertain"] == 1
    browser.topic_id = 43
    browser.visible, browser.unread = (5,), (5,)
    await eventually(lambda: coordinator.status()["counts"]["observed"] == 4)
    assert coordinator.status()["counts"]["uncertain"] == 2
    run_id = coordinator.status()["run"]["id"]
    assert [(key.topic_id, key.post_number) for key in store.post_sets(run_id)["observed"]] == [
        (42, 1), (42, 2), (42, 5), (43, 5),
    ]
    await coordinator.command("stop")
    assert not any(call in browser.calls for call in ("topics", "summary", "scroll", "blank"))
    assert not any(isinstance(call, tuple) and call[0] == "topic" for call in browser.calls)


async def test_passive_visibility_history_records_only_transitions(rig):
    coordinator, browser, store, _ = rig
    await prepare(coordinator)
    await coordinator.command("diagnose")

    def visibility():
        return [event["visibility"] for event in store.export_events()
                if event["kind"] == "visibility"]

    await eventually(lambda: visibility() == ["visible"])
    browser.visibility = "hidden"
    browser.visible = (99,)
    await eventually(lambda: visibility() == ["visible", "hidden"])
    snapshots = browser.calls.count("snapshot")
    await eventually(lambda: browser.calls.count("snapshot") > snapshots)
    assert visibility() == ["visible", "hidden"]
    assert coordinator.status()["counts"]["observed"] == 1
    browser.visibility = "visible"
    await eventually(lambda: visibility() == ["visible", "hidden", "visible"])
    assert coordinator.status()["counts"]["observed"] == 2


async def test_stopped_passive_snapshot_cannot_record_into_next_run(rig):
    coordinator, browser, store, _ = rig
    await prepare(coordinator)
    await coordinator.command("diagnose")
    await eventually(lambda: coordinator.status()["counts"]["observed"] == 1)
    old_sink = browser.sink
    old_generation = coordinator._generation
    await coordinator.command("stop")
    browser.visible = (2,)
    await coordinator.command("diagnose")
    await eventually(lambda: coordinator.status()["counts"]["observed"] == 1)
    events = store.export_events()
    await old_sink(Evidence("observed", coordinator.clock(), 42, (99,)))
    await old_sink(browser.ack((99,)))
    await coordinator._diagnose(old_generation)
    assert store.export_events() == events
    assert coordinator.status()["counts"] == {
        "observed": 1, "acknowledged": 0, "uncertain": 0,
    }


async def test_passive_snapshots_do_not_overlap_manual_diagnostic_action(rig):
    coordinator, browser, _, _ = rig
    await prepare(coordinator)
    await coordinator.command("diagnose")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_diagnostic(action):
        entered.set()
        await release.wait()

    browser.diagnostic_action = blocked_diagnostic
    manual = asyncio.create_task(coordinator.command("diagnostic_refresh"))
    try:
        await asyncio.wait_for(entered.wait(), 0.5)
        snapshots = browser.calls.count("snapshot")
        await asyncio.sleep(0.3)
        assert browser.calls.count("snapshot") == snapshots
    finally:
        release.set()
        await manual


@pytest.mark.parametrize("operation", ["open_topic", "scroll"])
@pytest.mark.parametrize("exited", [False, True])
async def test_non_snapshot_transport_failure_recovers_only_owned_process_exit(
    rig, operation, exited
):
    coordinator, browser, store, _ = rig
    original = getattr(browser, operation)
    failed = False

    async def fail_once(*args):
        nonlocal failed
        if not failed:
            failed = True
            browser.exited = exited
            raise ReaderError("browser_disconnected")
        return await original(*args)

    setattr(browser, operation, fail_once)
    await start(coordinator)
    await eventually(lambda: "restart" in browser.calls or state(coordinator) == "needs_user")
    if exited:
        assert browser.calls.count("restart") == 1
        assert store.run(coordinator.status()["run"]["id"])["restart_count"] == 1
        await eventually(lambda: "scroll" in browser.calls)
    else:
        assert "restart" not in browser.calls
        assert state(coordinator) == "needs_user"


@pytest.mark.parametrize("operation", ["topics", "snapshot"])
async def test_real_driver_delivery_cannot_cancel_coordinator_cleanup(rig, tmp_path, operation):
    from daily_checkin.reader.browser import BrowserDriver

    coordinator, browser, store, clock = rig
    driver = BrowserDriver(tmp_path / "profile")
    browser.set_sink = driver.set_sink
    await prepare(coordinator)

    async def restricted_operation(*args):
        await driver._deliver(
            Evidence("restriction", clock.time(), reason="rate_limited", wait_seconds=60),
            driver._generation,
            driver._sink,
        )
        raise ReaderError("rate_limited")

    setattr(browser, operation, restricted_operation)
    try:
        await coordinator.command("start")
    except ReaderError as error:
        assert error.code == "rate_limited"
    await eventually(lambda: state(coordinator) == "cooldown")
    assert store.restriction(clock.time()) is not None
    assert "blank" in browser.calls
    assert "scroll" not in browser.calls
    assert driver._sink is not None


async def test_diagnostic_stop_keeps_only_restriction_observation(rig):
    coordinator, browser, store, clock = rig
    await prepare(coordinator)
    await coordinator.command("diagnose")
    await coordinator.command("stop")
    await browser.emit(Evidence("observed", clock.time(), 42, (99,)))
    await browser.emit(browser.ack((99,)))
    await browser.emit(
        Evidence("restriction", clock.time(), reason="rate_limited", wait_seconds=60)
    )
    assert coordinator.status()["counts"] == {"observed": 0, "acknowledged": 0, "uncertain": 0}
    assert store.restriction(clock.time()) is not None
    assert state(coordinator) == "stopped"


async def test_concurrent_close_extends_stop_cleanup_gate(rig):
    coordinator, browser, _, _ = rig
    await start(coordinator)
    blank_entered = asyncio.Event()
    close_entered = asyncio.Event()
    release_blank = asyncio.Event()
    release_close = asyncio.Event()

    async def blocked_blank():
        blank_entered.set()
        await release_blank.wait()

    async def blocked_close():
        close_entered.set()
        await release_close.wait()
        browser.is_open = False

    browser.blank = blocked_blank
    browser.close = blocked_close
    stopping = asyncio.create_task(coordinator.command("stop"))
    await blank_entered.wait()
    closing = asyncio.create_task(coordinator.command("close"))
    try:
        await asyncio.sleep(0)
        release_blank.set()
        await asyncio.wait_for(close_entered.wait(), 0.5)
        with pytest.raises(ReaderError) as error:
            await coordinator.command("start")
        assert error.value.code == "busy"
    finally:
        release_blank.set()
        release_close.set()
        await asyncio.gather(stopping, closing)
    assert state(coordinator) == "stopped"
    assert not browser.is_open


@pytest.mark.parametrize("operation", ["identity", "open_topic"])
@pytest.mark.parametrize("budget", ["rest", "daily"])
async def test_intertopic_navigation_time_counts_before_next_read(rig, operation, budget):
    coordinator, browser, _, clock = rig
    browser.topic_list = [Topic(42, 1, 1), Topic(43, 1, 1)]
    browser.bottom = browser.complete = True
    original = getattr(browser, operation)

    async def delayed_transition(*args):
        opened = [call for call in browser.calls if isinstance(call, tuple) and call[0] == "topic"]
        if len(opened) == 1:
            clock.advance(6)
        return await original(*args)

    setattr(browser, operation, delayed_transition)
    await start(
        coordinator,
        rest_after_seconds=5 if budget == "rest" else 600,
        rest_seconds=60,
        daily_budget_seconds=5 if budget == "daily" else 3600,
    )
    await eventually(lambda: state(coordinator) in {"resting", "completed"})
    assert coordinator.status()["run"]["active_seconds"] >= 6
    assert coordinator.status()["active_today"] >= 6
    assert browser.calls.count("snapshot") == 1
    if budget == "rest":
        assert state(coordinator) == "resting"
    else:
        assert coordinator.status()["run"]["reason"] == "daily_budget"


async def test_initial_topic_open_does_not_charge_active_time(rig):
    coordinator, browser, _, clock = rig
    original = browser.open_topic

    async def delayed_open(*args):
        clock.advance(6)
        await original(*args)

    browser.open_topic = delayed_open
    browser.bottom = browser.complete = True
    await start(coordinator, daily_budget_seconds=5)
    await eventually(lambda: state(coordinator) == "completed")
    assert coordinator.status()["run"]["reason"] == "queue_empty"
    assert coordinator.status()["run"]["active_seconds"] < 1


async def test_next_topic_open_after_rest_does_not_charge_detached_time(rig):
    coordinator, browser, _, clock = rig
    browser.topic_list = [Topic(42, 1, 1), Topic(43, 1, 1)]
    browser.bottom = browser.complete = True
    browser.snapshot_clock_advance = 2
    original = browser.open_topic

    async def delayed_reopen(topic_id, post_number=1):
        if topic_id == 43:
            clock.advance(6)
        await original(topic_id, post_number)

    browser.open_topic = delayed_reopen
    await start(coordinator, rest_after_seconds=1, rest_seconds=10)
    await eventually(lambda: state(coordinator) == "resting")
    browser.snapshot_clock_advance = 0
    clock.advance(11)
    await eventually(lambda: state(coordinator) == "completed")
    assert coordinator.status()["run"]["reason"] == "queue_empty"
    assert 2 <= coordinator.status()["run"]["active_seconds"] < 3


async def test_recovery_charges_prior_active_interval_but_not_restart(rig):
    coordinator, browser, _, clock = rig
    snapshot = browser.snapshot
    restart = browser.restart
    failed = False

    async def delayed_failure():
        nonlocal failed
        if not failed:
            failed = True
            clock.advance(4)
            browser.exited = True
        return await snapshot()

    async def delayed_restart():
        clock.advance(60)
        await restart()

    browser.snapshot = delayed_failure
    browser.restart = delayed_restart
    browser.bottom = browser.complete = True
    await start(coordinator)
    await eventually(lambda: state(coordinator) == "completed")
    assert browser.calls.count("restart") == 1
    assert 4 <= coordinator.status()["run"]["active_seconds"] < 5
