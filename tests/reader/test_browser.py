import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from daily_checkin.reader import browser as browser_module
from daily_checkin.reader.browser import BrowserDriver
from daily_checkin.reader.models import Evidence, Identity, ReaderError, RunOptions
from daily_checkin.reader.coordinator import Coordinator
from daily_checkin.reader.storage import Store


def test_construction_and_process_status_are_passive(tmp_path):
    driver = BrowserDriver(tmp_path / "profile")
    assert not driver.is_open
    assert not driver.process_exited()
    assert not driver.profile_dir.exists()
    driver._process = Mock(poll=Mock(return_value=None))
    driver._browser = Mock(is_connected=Mock(return_value=False))
    assert not driver.process_exited()
    driver._process.poll.return_value = 1
    assert driver.process_exited()
    driver._intentional_close = True
    assert not driver.process_exited()


@pytest.mark.parametrize("channel", ["firefox", "../chrome", "", None])
def test_channel_allowlist(tmp_path, channel):
    with pytest.raises(ReaderError, match="invalid_request"):
        BrowserDriver(tmp_path / "profile", channel)


@pytest.mark.parametrize("topic,post", [(True, 1), (0, 1), (1, False), ("1/../../", 1)])
async def test_navigation_validates_before_browser_access(tmp_path, topic, post):
    driver = BrowserDriver(tmp_path)
    with pytest.raises(ReaderError, match="invalid_request"):
        await driver.open_topic(topic, post)


async def test_no_implicit_launch(tmp_path):
    driver = BrowserDriver(tmp_path)
    for operation in (driver.identity, lambda: driver.topics(RunOptions()), driver.snapshot):
        with pytest.raises(ReaderError, match="browser_closed"):
            await operation()
    assert not tmp_path.joinpath("DevToolsActivePort").exists()


async def test_orphan_endpoint_refused(tmp_path):
    (tmp_path / "DevToolsActivePort").write_text("9222\n/devtools/browser/old")
    driver = BrowserDriver(tmp_path)
    with pytest.raises(ReaderError, match="manual_close_required"):
        await driver.open_login()


def test_default_profile_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    with pytest.raises(ReaderError, match="invalid_request"):
        BrowserDriver(tmp_path / "Microsoft/Edge/User Data/Default")


@pytest.mark.parametrize("name", ["google-chrome", "chromium", "microsoft-edge"])
def test_linux_default_profiles_and_children_refused(monkeypatch, tmp_path, name):
    monkeypatch.setattr(browser_module, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for profile in (tmp_path / name, tmp_path / name / "Default"):
        with pytest.raises(ReaderError, match="invalid_request"):
            BrowserDriver(profile, "chromium")
    assert not (tmp_path / name).exists()


@pytest.mark.parametrize("channel,command", [
    ("chrome", "google-chrome"), ("chromium", "chromium"), ("msedge", "microsoft-edge"),
])
def test_linux_browser_found_on_path(monkeypatch, tmp_path, channel, command):
    executable = tmp_path / command
    executable.write_text("placeholder", encoding="ascii")
    executable.chmod(0o700)
    monkeypatch.setattr(browser_module, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(browser_module.shutil, "which",
                        lambda name: str(executable) if name == command else None)
    driver = BrowserDriver(tmp_path / "profile", channel, headless=True)
    assert driver._executable() == executable.resolve()
    assert driver._headless
    assert not driver.profile_dir.exists()


def test_explicit_executable_is_absolute_and_does_not_fallback(monkeypatch, tmp_path):
    with pytest.raises(ReaderError, match="invalid_request"):
        BrowserDriver(tmp_path / "profile", executable_path="relative/browser")
    driver = BrowserDriver(tmp_path / "profile", executable_path=tmp_path / "missing")
    monkeypatch.setattr(browser_module.shutil, "which", Mock(side_effect=AssertionError))
    with pytest.raises(ReaderError, match="browser_missing"):
        driver._executable()
    executable = tmp_path / "browser.exe"
    executable.write_text("placeholder", encoding="ascii")
    executable.chmod(0o700)
    driver = BrowserDriver(tmp_path / "profile", executable_path=executable, headless=True)
    assert driver._executable() == executable.resolve()
    assert not driver.profile_dir.exists()


@pytest.mark.parametrize("value", ["true", 1, None])
def test_headless_parameter_requires_boolean(tmp_path, value):
    with pytest.raises(ReaderError, match="invalid_request"):
        BrowserDriver(tmp_path / "profile", headless=value)


async def test_restriction_and_sink_generation_redacted(tmp_path):
    driver = BrowserDriver(tmp_path)
    first, second = [], []

    async def sink_one(event):
        first.append(event)

    async def sink_two(event):
        second.append(event)

    driver.set_sink(sink_one)
    request = SimpleNamespace(
        url="https://linux.do/topics/timings",
        method="POST",
        post_data="topic_id=1&topic_time=100&timings%5B1%5D=100",
    )
    driver._on_request(request)
    driver.set_sink(None)
    driver.set_sink(sink_two)
    response = SimpleNamespace(
        request=request,
        url=request.url,
        status=200,
        headers={"content-type": "text/plain"},
        body=AsyncMock(return_value=b""),
    )
    driver._on_response(response)
    await driver._drain()
    assert first == second == []
    driver._on_request(request)
    response.status = 403
    response.body.return_value = b"<html>secret account token</html>"
    driver._on_response(response)
    await driver._drain()
    assert len(second) == 1
    assert second[0].reason == "forbidden"
    assert "secret" not in repr(second)
    assert not driver._tasks


async def test_sink_failures_drained(tmp_path):
    driver = BrowserDriver(tmp_path)

    async def broken(_event):
        raise RuntimeError("secret")

    driver.set_sink(broken)
    driver._schedule(
        driver._deliver(
            Evidence("visibility", at=1, visibility="hidden"), driver._generation, broken
        )
    )
    await driver._drain()
    assert not driver._tasks


async def test_summary_rechecks_fresh_identity(tmp_path):
    driver = BrowserDriver(tmp_path)
    driver.identity = AsyncMock(return_value=Identity(2, "other"))
    driver._get_json = AsyncMock()
    with pytest.raises(ReaderError, match="identity_mismatch"):
        await driver.summary(Identity(1, "reader"), 1)
    driver._get_json.assert_not_called()


async def test_api_restriction_raises_and_delivers(tmp_path):
    driver = BrowserDriver(tmp_path)
    events = []

    async def sink(event):
        events.append(event)

    driver.set_sink(sink)
    response = SimpleNamespace(
        status=429,
        headers={"retry-after": "30"},
        body=AsyncMock(return_value=b""),
        dispose=AsyncMock(),
    )
    driver._context = SimpleNamespace(request=SimpleNamespace(get=AsyncMock(return_value=response)))
    driver._browser = Mock(is_connected=Mock(return_value=True))
    driver._process = Mock(poll=Mock(return_value=None))
    driver._page = Mock(is_closed=Mock(return_value=False))
    with pytest.raises(ReaderError, match="rate_limited"):
        await driver.identity()
    assert events[0].wait_seconds == 30
    response.dispose.assert_awaited_once()


async def test_blank_timeout_reports_failure(tmp_path):
    driver = BrowserDriver(tmp_path)
    driver._browser = Mock(is_connected=Mock(return_value=True))
    driver._process = Mock(poll=Mock(return_value=None))
    driver._page = Mock(
        is_closed=Mock(return_value=False), goto=AsyncMock(side_effect=TimeoutError)
    )
    with pytest.raises(ReaderError, match="browser_unresponsive"):
        await driver.blank()


@pytest.mark.parametrize("process_state", ["never_opened", "exited", "disconnected"])
async def test_blank_requires_process_or_document_absence_not_cdp_disconnect(
    tmp_path, process_state
):
    driver = BrowserDriver(tmp_path)
    if process_state != "never_opened":
        driver._process = Mock(poll=Mock(return_value=0 if process_state == "exited" else None))
        driver._browser = Mock(is_connected=Mock(return_value=False))
    if process_state == "disconnected":
        with pytest.raises(ReaderError, match="browser_disconnected"):
            await driver.blank()
        driver._process.terminate.assert_not_called()
        driver._process.kill.assert_not_called()
    else:
        await driver.blank()
    assert not tmp_path.joinpath("DevToolsActivePort").exists()


async def test_confirmed_zero_length_does_not_require_cdp_body(tmp_path):
    driver = BrowserDriver(tmp_path)
    response = SimpleNamespace(
        headers={"content-length": "0"},
        body=AsyncMock(side_effect=RuntimeError("CDP unavailable")),
    )
    assert await driver._read_body(response, 65536, completed=True) == ""
    response.body.assert_not_called()


async def test_empty_timing_waits_for_requestfinished_not_playwright_finished(tmp_path):
    driver = BrowserDriver(tmp_path)
    events = []

    async def sink(event):
        events.append(event)

    driver.set_sink(sink)
    request = SimpleNamespace(
        url="https://linux.do/topics/timings",
        method="POST",
        post_data="topic_id=1&topic_time=1&timings%5B1%5D=1",
    )
    driver._on_request(request)
    response = SimpleNamespace(
        request=request,
        status=200,
        headers={"content-length": "0"},
        finished=AsyncMock(side_effect=AssertionError("leaky API")),
        body=AsyncMock(side_effect=RuntimeError("CDP empty body")),
    )
    driver._on_response(response)
    assert not events
    driver._on_request_finished(request)
    await driver._drain()
    assert events[0].kind == "acknowledged"
    response.finished.assert_not_called()


async def test_unavailable_forbidden_body_preserves_restriction(tmp_path):
    driver = BrowserDriver(tmp_path)
    events = []

    async def sink(event):
        events.append(event)

    driver.set_sink(sink)
    request = SimpleNamespace(
        url="https://linux.do/topics/timings",
        method="POST",
        post_data="topic_id=1&topic_time=1&timings%5B1%5D=1",
    )
    driver._on_request(request)
    response = SimpleNamespace(
        request=request,
        status=403,
        headers={},
        body=AsyncMock(side_effect=RuntimeError("unavailable")),
    )
    driver._on_response(response)
    await driver._drain()
    assert events[0].reason == "forbidden"


@pytest.mark.parametrize("action", ["close", "shutdown"])
@pytest.mark.parametrize("observer_started", [False, True])
async def test_known_header_restriction_survives_close_before_body(
    tmp_path, action, observer_started
):
    driver = BrowserDriver(tmp_path / "profile")
    store = Store(tmp_path / "reader.sqlite3")
    coordinator = Coordinator(store, driver)
    body_started = asyncio.Event()

    async def delayed_body():
        body_started.set()
        await asyncio.Event().wait()

    request = SimpleNamespace(
        url="https://linux.do/topics/timings", method="POST",
        post_data="topic_id=1&topic_time=1&timings%5B1%5D=1",
    )
    response = SimpleNamespace(
        request=request, status=429, headers={"retry-after": "120"}, body=delayed_body
    )
    try:
        driver._on_request(request)
        driver._on_response(response)
        if observer_started:
            await asyncio.wait_for(body_started.wait(), timeout=1)
        if action == "shutdown":
            await coordinator.shutdown()
        else:
            await coordinator.command("close")
        restriction = store.restriction(coordinator.clock())
        assert restriction is not None
        assert restriction["reason"] == "rate_limited"
        assert restriction["until"] - restriction["imposed_at"] == 120
        assert not driver._tasks
    finally:
        await coordinator.shutdown()
        store.close()


async def test_header_restriction_is_persisted_before_body_and_extended_by_body(tmp_path):
    driver = BrowserDriver(tmp_path / "profile")
    store = Store(tmp_path / "reader.sqlite3")
    coordinator = Coordinator(store, driver)
    body_started, release = asyncio.Event(), asyncio.Event()

    async def delayed_body():
        body_started.set()
        await release.wait()
        return b'{"extras":{"wait_seconds":300}}'

    request = SimpleNamespace(url="https://linux.do/latest.json", method="GET")
    response = SimpleNamespace(
        request=request, status=429, headers={"retry-after": "120"}, body=delayed_body
    )
    try:
        driver._on_request(request)
        driver._on_response(response)
        await asyncio.wait_for(body_started.wait(), timeout=1)
        restriction = store.restriction(coordinator.clock())
        assert restriction is not None
        assert restriction["until"] - restriction["imposed_at"] == 120
        release.set()
        await driver._drain()
        restriction = store.restriction(coordinator.clock())
        assert restriction["until"] - restriction["imposed_at"] == 300
    finally:
        release.set()
        await coordinator.shutdown()
        store.close()


async def test_oversized_api_body_cannot_parse_as_json(tmp_path):
    driver = BrowserDriver(tmp_path)
    response = SimpleNamespace(
        status=200,
        headers={"content-type": "application/json", "content-length": "9999999"},
        body=AsyncMock(),
        dispose=AsyncMock(),
    )
    driver._context = SimpleNamespace(request=SimpleNamespace(get=AsyncMock(return_value=response)))
    driver._browser = Mock(is_connected=Mock(return_value=True))
    driver._process = Mock(poll=Mock(return_value=None))
    driver._page = Mock(is_closed=Mock(return_value=False))
    with pytest.raises(ReaderError, match="response_unsupported"):
        await driver.identity()
    response.body.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "https://linux.do.evil/t/1/1",
        "https://linux.do/t/1/1?secret=1",
        "https://other.test/t/1/1",
        "https://linux.do/t/../../1",
        "https://linux.do@evil/",
    ],
)
def test_url_allowlist_rejects_external_and_arbitrary_urls(tmp_path, url):
    assert BrowserDriver(tmp_path)._canonical(url) is None


async def test_navigation_challenge_raises_even_without_sink(tmp_path):
    driver = BrowserDriver(tmp_path)
    response = SimpleNamespace(
        status=200,
        headers={"cf-mitigated": "challenge"},
        body=AsyncMock(return_value=b"<html></html>"),
    )
    driver._browser = Mock(is_connected=Mock(return_value=True))
    driver._process = Mock(poll=Mock(return_value=None))
    driver._page = Mock(
        is_closed=Mock(return_value=False),
        goto=AsyncMock(return_value=response),
        url="https://linux.do/",
    )
    with pytest.raises(ReaderError, match="challenge"):
        await driver._goto("/")


async def test_diagnostic_invalid_action_never_launches(tmp_path):
    driver = BrowserDriver(tmp_path)
    with pytest.raises(ReaderError, match="invalid_action"):
        await driver.diagnostic_action("https://evil.test")
    assert not driver.is_open


async def test_navigation_event_keeps_original_attachment(tmp_path):
    driver = BrowserDriver(tmp_path)
    newer_sink = AsyncMock()
    driver.set_sink(AsyncMock())
    response = SimpleNamespace(status=403, headers={}, body=AsyncMock(return_value=b""))

    async def goto(*_args, **_kwargs):
        driver.set_sink(newer_sink)
        return response

    driver._browser = Mock(is_connected=Mock(return_value=True))
    driver._process = Mock(poll=Mock(return_value=None))
    driver._page = Mock(is_closed=Mock(return_value=False), goto=goto, url="https://linux.do/")
    with pytest.raises(ReaderError, match="forbidden"):
        await driver._goto("/")
    newer_sink.assert_not_called()


@pytest.mark.parametrize("slug", ["welcome-topic", "%E6%B5%8B%E8%AF%95"])
def test_observed_slugged_topic_normalizes_but_builder_remains_numeric(tmp_path, slug):
    driver = BrowserDriver(tmp_path)
    assert driver._canonical(f"https://linux.do/t/{slug}/10/2") == "https://linux.do/t/10/2"
    with pytest.raises(ReaderError, match="origin_not_allowed"):
        driver._url(f"/t/{slug}/10/2")


async def test_supported_api_json_larger_than_evidence_cap_is_not_false_uncertainty(tmp_path):
    driver = BrowserDriver(tmp_path)
    sink = AsyncMock()
    driver.set_sink(sink)
    response = SimpleNamespace(
        status=200,
        headers={"content-type": "application/json"},
        body=AsyncMock(return_value=(b'{"padding":"' + b"x" * 70000 + b'"}')),
        dispose=AsyncMock(),
    )
    driver._context = SimpleNamespace(request=SimpleNamespace(get=AsyncMock(return_value=response)))
    driver._browser = Mock(is_connected=Mock(return_value=True))
    driver._process = Mock(poll=Mock(return_value=None))
    driver._page = Mock(is_closed=Mock(return_value=False))
    assert "padding" in await driver._get_json("/t/10.json")
    sink.assert_not_called()
    assert driver._context.request.get.call_args.kwargs["max_redirects"] == 0


async def test_response_cleanup_does_not_expose_transport_exception(tmp_path):
    driver = BrowserDriver(tmp_path)
    response = SimpleNamespace(
        status=401,
        headers={},
        body=AsyncMock(return_value=b""),
        dispose=AsyncMock(side_effect=RuntimeError("secret transport data")),
    )
    driver._context = SimpleNamespace(request=SimpleNamespace(get=AsyncMock(return_value=response)))
    driver._browser = Mock(is_connected=Mock(return_value=True))
    driver._process = Mock(poll=Mock(return_value=None))
    driver._page = Mock(is_closed=Mock(return_value=False))
    with pytest.raises(ReaderError, match="needs_login"):
        await driver.identity()


async def test_sink_can_detach_itself_without_cancelling_halt(tmp_path):
    driver = BrowserDriver(tmp_path)
    completed = []

    async def sink(_event):
        driver.set_sink(None)
        await asyncio.sleep(0)
        completed.append(True)

    driver.set_sink(sink)
    request = SimpleNamespace(
        url="https://linux.do/topics/timings",
        method="POST",
        post_data="topic_id=1&topic_time=1&timings%5B1%5D=1",
    )
    driver._on_request(request)
    response = SimpleNamespace(
        request=request, status=403, headers={}, body=AsyncMock(return_value=b"")
    )
    driver._on_response(response)
    await driver._drain()
    assert completed == [True]


async def test_sink_uses_calling_task_so_coordinator_does_not_cancel_ancestor(tmp_path):
    driver = BrowserDriver(tmp_path)
    caller = asyncio.current_task()
    seen = []

    async def sink(_event):
        seen.append(asyncio.current_task())

    driver.set_sink(sink)
    await driver._deliver(
        Evidence("visibility", at=1, visibility="hidden"), driver._generation, sink
    )
    assert seen == [caller]


async def test_cancelled_close_still_terminates_owned_process(tmp_path):
    driver = BrowserDriver(tmp_path)
    process = Mock(poll=Mock(return_value=None))
    process.terminate.side_effect = lambda: setattr(process.poll, "return_value", 0)
    driver._process = process
    entered = asyncio.Event()

    async def blocked_cdp():
        entered.set()
        await asyncio.Event().wait()

    driver._browser = Mock(
        is_connected=Mock(return_value=True), new_browser_cdp_session=blocked_cdp
    )
    closing = asyncio.create_task(driver.close())
    await entered.wait()
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    process.terminate.assert_called_once()
    assert not driver.process_exited()


async def test_cancelled_close_during_restriction_delivery_still_cleans_owned_process(tmp_path):
    driver = BrowserDriver(tmp_path)
    process = Mock(poll=Mock(return_value=None))
    process.terminate.side_effect = lambda: setattr(process.poll, "return_value", 0)
    driver._process = process
    entered, release = asyncio.Event(), asyncio.Event()

    async def sink(_event):
        entered.set()
        await release.wait()

    driver.set_sink(sink)
    request = SimpleNamespace(url="https://linux.do/latest.json", method="GET")
    driver._on_request(request)
    driver._on_response(SimpleNamespace(
        request=request, status=429, headers={"retry-after": "120"},
        body=AsyncMock(return_value=b""),
    ))
    await entered.wait()
    closing = asyncio.create_task(driver.close())
    try:
        await asyncio.sleep(0)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        process.terminate.assert_called_once()
    finally:
        release.set()
        await driver.close()


async def test_stalled_close_finishes_within_outer_shutdown_budget(tmp_path):
    driver = BrowserDriver(tmp_path)
    process = Mock(poll=Mock(return_value=None))
    process.terminate.side_effect = lambda: setattr(process.poll, "return_value", 0)
    driver._process = process
    driver._browser = Mock(
        is_connected=Mock(return_value=True),
        new_browser_cdp_session=AsyncMock(side_effect=lambda: None),
    )

    async def blocked_cdp():
        await asyncio.Event().wait()

    driver._browser.new_browser_cdp_session = blocked_cdp
    await asyncio.wait_for(driver.close(), timeout=4)
    process.terminate.assert_called_once()


@pytest.mark.parametrize(
    "head,expected",
    [
        (b"<title>Normal topic</title>", None),
        (b"<title>Just a moment...</title>", "challenge"),
    ],
)
async def test_large_successful_html_uses_only_document_head_for_restrictions(
    tmp_path, head, expected
):
    driver = BrowserDriver(tmp_path)
    events = []

    async def sink(event):
        events.append(event)

    driver.set_sink(sink)
    request = SimpleNamespace(url="https://linux.do/t/10/1", method="GET")
    driver._on_request(request)
    body = b"<!doctype html><html><head>" + head + b"</head><body>" + b"x" * 70000
    response = SimpleNamespace(
        request=request,
        status=200,
        headers={"content-type": "text/html"},
        body=AsyncMock(return_value=body),
    )
    driver._on_response(response)
    await driver._drain()
    assert [event.reason for event in events] == ([] if expected is None else [expected])


@pytest.mark.parametrize("status,reason", [(429, "rate_limited"), (403, "forbidden")])
@pytest.mark.parametrize("headers_before_detach", [False, True])
async def test_stale_restriction_retains_original_sink_not_new_run(
    tmp_path, status, reason, headers_before_detach
):
    driver = BrowserDriver(tmp_path)
    captured, newer = [], []

    async def original_sink(event):
        captured.append(event)

    async def newer_sink(event):
        newer.append(event)

    driver.set_sink(original_sink)
    request = SimpleNamespace(
        url="https://linux.do/topics/timings",
        method="POST",
        post_data="topic_id=1&topic_time=1&timings%5B1%5D=1",
    )
    driver._on_request(request)
    response = SimpleNamespace(
        request=request,
        status=status,
        headers={"retry-after": "120", "content-length": "0"},
        body=AsyncMock(side_effect=RuntimeError("CDP empty body")),
    )
    if headers_before_detach:
        driver._on_response(response)
        await asyncio.sleep(0)
    driver.set_sink(None)
    driver.set_sink(newer_sink)
    if not headers_before_detach:
        driver._on_response(response)
    driver._on_request_finished(request)
    await driver._drain()
    assert [event.reason for event in captured] == [reason]
    assert captured[0].wait_seconds == 120
    assert newer == []
    assert not driver._requests and not driver._finishing
