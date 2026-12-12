import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import sys
import threading
import time

import pytest

from daily_checkin.reader.browser import BrowserDriver
from daily_checkin.reader.coordinator import Coordinator
from daily_checkin.reader.models import Identity, ReaderError, RunOptions
from daily_checkin.reader.storage import Store


@pytest.fixture
def browser_options(tmp_path):
    """Use only a fresh profile; missing optional browsers are explicit skips."""
    selected = os.environ.get("LINUXDO_TEST_BROWSER")
    executable = os.environ.get("LINUXDO_TEST_BROWSER_EXECUTABLE")
    channels = (selected,) if selected else (
        ("chromium", "chrome", "msedge") if sys.platform.startswith("linux")
        else ("msedge", "chrome", "chromium")
    )
    for channel in channels:
        options = {
            "channel": channel,
            "executable_path": Path(executable) if executable else None,
            "headless": True,
        }
        try:
            BrowserDriver(tmp_path / "browser-detection", **options)._executable()
        except ReaderError as error:
            if error.code == "browser_missing" and not executable and not selected:
                continue
            pytest.fail(f"Invalid browser test configuration: {error.code}")
        return options
    pytest.skip("No installed browser for the localhost integration test: " + ", ".join(channels))


@pytest.fixture
def local_site():
    fixture = (Path(__file__).parent / "fixtures/discourse.html").read_bytes()
    state = {"timing": 200, "body": b"", "get_count": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            state["get_count"] += 1
            data = {
                "/session/current.json": b'{"current_user":{"id":1,"username":"reader"}}',
                "/latest.json": (
                    b'{"topic_list":{"topics":[{"id":10,"category_id":2,"posts_count":2}]}}'
                ),
                "/t/10.json": (
                    b'{"id":10,"post_stream":{"stream":[101,102],'
                    b'"posts":[{"id":101,"post_number":1}]}}'
                ),
                "/u/reader/summary.json": b'{"user_summary":{"posts_read_count":7}}',
            }.get(self.path, fixture)
            self.send_response(200)
            self.send_header(
                "Content-Type", "application/json" if self.path.endswith("json") else "text/html"
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if "response_gate" in state:
                state["request_started"].set()
                state["response_gate"].wait(timeout=5)
            self.send_response(state["timing"])
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(state["body"])))
            if "retry_after" in state:
                self.send_header("Retry-After", state["retry_after"])
            self.end_headers()
            if "body_gate" in state:
                state["body_gate"].wait(timeout=5)
            try:
                self.wfile.write(state["body"])
            except ConnectionError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", state
    server.shutdown()
    server.server_close()
    thread.join()


async def test_owned_browser_local_contract(tmp_path, local_site, browser_options):
    origin, state = local_site
    driver = BrowserDriver(tmp_path / "dedicated", **browser_options)
    driver._test_origin = origin
    events = []

    async def sink(event):
        events.append(event)

    driver.set_sink(sink)
    try:
        await driver.open_login()
        assert driver.is_open
        assert f"--user-data-dir={driver.profile_dir}" in driver._process.args
        assert "--remote-debugging-port=0" in driver._process.args
        assert "--remote-debugging-address=127.0.0.1" in driver._process.args
        assert "--headless=new" in driver._process.args
        assert "--no-sandbox" not in driver._process.args
        assert await driver.identity() == Identity(1, "reader")
        assert (await driver.topics(RunOptions()))[0].topic_id == 10
        assert (await driver.summary(Identity(1, "reader"), 1))["metrics"] == {
            "posts_read_count": 7
        }
        await driver.open_topic(10)
        await driver._page.set_viewport_size({"width": 900, "height": 160})
        assert not (await driver.snapshot()).stream_complete
        await driver._page.set_viewport_size({"width": 900, "height": 600})
        snap = await driver.snapshot()
        assert snap.visible_posts == (1, 2)
        assert snap.unread_posts == (1,)
        assert snap.marker_supported and snap.stream_complete and snap.at_bottom
        assert snap.identity == Identity(1, "reader")
        driver._stream_ids.add(103)
        assert not (await driver.snapshot()).stream_complete
        driver._stream_ids.remove(103)
        await driver._page.locator(".topic-post").first.evaluate(
            "e => e.parentNode.appendChild(e.cloneNode(true))"
        )
        mutated = await driver.snapshot()
        assert mutated.topic_id is None and not mutated.marker_supported
        await driver._page.locator(".topic-post").last.evaluate("e => e.remove()")
        await driver.diagnostic_action("refresh")
        await driver.diagnostic_action("new_tab")
        assert len(driver._context.pages) == 1
        await driver.scroll()
        await driver._page.locator("#timing").click()
        for _ in range(50):
            if any(event.kind == "acknowledged" for event in events):
                break
            await asyncio.sleep(0.05)
        assert any(
            event.kind == "acknowledged" and event.post_numbers == (1,) for event in events
        ), events
        for status, body, reason in [
            (200, b"<html>not timing</html>", "response_unsupported"),
            (403, b"<html>forbidden</html>", "forbidden"),
        ]:
            events.clear()
            state.update(timing=status, body=body)
            await driver._page.locator("#timing").click()
            for _ in range(50):
                if events:
                    break
                await asyncio.sleep(0.05)
            assert events[-1].reason == reason
            assert not any(event.kind == "acknowledged" for event in events)
        await driver._page.locator(".topic-meta-data").evaluate_all(
            "els => els.forEach(e => e.remove())"
        )
        assert not (await driver.snapshot()).marker_supported
        await driver._page.locator(".post-stream").evaluate("e => e.remove()")
        empty = await driver.snapshot()
        assert empty.topic_id is None and not empty.stream_complete
        assert not empty.marker_supported
        await driver.blank()
        assert driver._page.url == "about:blank"
        assert await driver.identity() == Identity(1, "reader")
        await driver.restart()
        assert driver._page.url == "about:blank"
        assert not driver.process_exited()
        driver._process.terminate()
        await asyncio.wait_for(asyncio.to_thread(driver._process.wait), timeout=10)
        assert driver.process_exited()
        await driver.restart()
        assert driver.is_open and driver._page.url == "about:blank"
    finally:
        await driver.close()
    assert not driver.is_open and not driver.process_exited()
    assert not driver._tasks


async def test_new_driver_recovers_profile_after_browser_process_exit(
    tmp_path, local_site, browser_options,
):
    origin, _ = local_site
    profile = tmp_path / "dedicated"
    previous = BrowserDriver(profile, **browser_options)
    previous._test_origin = origin
    replacement = None
    abandoned = False
    try:
        await previous.open_login()
        owner = (profile / ".linuxdo-reader-profile").read_bytes()
        sentinel = profile / "reader-test-sentinel"
        sentinel.write_text("preserve profile contents", encoding="ascii")
        # Lose the browser abruptly, then drop its CDP connection without releasing
        # markers. A new program has no previous Popen handle or in-memory record.
        previous._process.kill()
        await asyncio.wait_for(asyncio.to_thread(previous._process.wait), timeout=10)
        await previous._playwright.stop()
        previous._playwright = None
        abandoned = True
        assert (profile / ".linuxdo-reader-process").is_file()

        replacement = BrowserDriver(profile, **browser_options)
        replacement._test_origin = origin
        await replacement.open_login()
        assert replacement.is_open
        assert await replacement.identity() == Identity(1, "reader")
        assert (profile / ".linuxdo-reader-profile").read_bytes() == owner
        assert sentinel.read_text(encoding="ascii") == "preserve profile contents"
    finally:
        if replacement is not None:
            await replacement.close()
        if not abandoned:
            await previous.close()
    assert not (profile / ".linuxdo-reader-process").exists()
    assert not (profile / "DevToolsActivePort").exists()


@pytest.mark.parametrize("status,reason", [(429, "rate_limited"), (403, "forbidden")])
async def test_delayed_restriction_after_stop_is_persisted_and_blocks_access(
    tmp_path, local_site, browser_options, status, reason
):
    origin, state = local_site
    state.update(timing=status, request_started=threading.Event(), response_gate=threading.Event())
    driver = BrowserDriver(tmp_path / "dedicated", **browser_options)
    driver._test_origin = origin
    store = Store(tmp_path / "reader.sqlite3")
    coordinator = Coordinator(store, driver)
    try:
        await coordinator.command("login")
        await coordinator.command("bind")
        await coordinator.command("diagnose")
        await driver._page.locator("#timing").click()
        assert await asyncio.to_thread(state["request_started"].wait, 3)
        await coordinator.command("stop")
        assert coordinator.status()["run"]["state"] == "stopped"
        state["response_gate"].set()
        for _ in range(60):
            if store.restriction(time.time()) is not None:
                break
            await asyncio.sleep(0.05)
        restriction = store.restriction(time.time())
        assert restriction is not None and restriction["reason"] == reason
        assert coordinator.status()["run"]["state"] == "stopped"
        assert coordinator.status()["counts"]["acknowledged"] == 0
        before = state["get_count"]
        with pytest.raises(ReaderError):
            await coordinator.command("login")
        assert state["get_count"] == before
    finally:
        state["response_gate"].set()
        await coordinator.shutdown()
        store.close()


@pytest.mark.parametrize("action", ["close", "shutdown"])
async def test_header_only_429_survives_owned_browser_close(
    tmp_path, local_site, browser_options, action,
):
    origin, state = local_site
    state.update(timing=429, retry_after="120", body=b"delayed", body_gate=threading.Event())
    driver = BrowserDriver(tmp_path / "dedicated", **browser_options)
    driver._test_origin = origin
    store = Store(tmp_path / "reader.sqlite3")
    coordinator = Coordinator(store, driver)
    headers_received = asyncio.Event()
    try:
        await coordinator.command("login")
        await coordinator.command("bind")
        await coordinator.command("diagnose")
        driver._context.on(
            "response", lambda response: headers_received.set() if response.status == 429 else None
        )
        await driver._page.locator("#timing").click()
        await asyncio.wait_for(headers_received.wait(), timeout=3)
        if action == "shutdown":
            await coordinator.shutdown()
        else:
            await coordinator.command("close")
        restriction = store.restriction(time.time())
        assert restriction is not None and restriction["reason"] == "rate_limited"
        assert restriction["until"] - restriction["imposed_at"] == 120
        assert coordinator.status()["counts"]["acknowledged"] == 0
        assert not driver.is_open and not driver._tasks
    finally:
        state["body_gate"].set()
        await coordinator.shutdown()
        store.close()
