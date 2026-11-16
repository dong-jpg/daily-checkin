"""An explicitly launched, profile-scoped browser with passive evidence capture."""

import asyncio
from collections.abc import Awaitable, Callable
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import unquote, urlsplit

from playwright.async_api import async_playwright

from .adapter import parse_identity, parse_summary, parse_topic, parse_topics
from .browser_profile import BrowserProfile
from .evidence import classify_response, parse_timing_request
from .models import ORIGIN, Evidence, Identity, PageSnapshot, ReaderError, RunOptions

_MAX_BODY = 65536
_MAX_JSON = 2 * 1024 * 1024
_HEADERS = (
    "content-type",
    "content-length",
    "retry-after",
    "cf-mitigated",
    "discourse-readonly",
    "location",
    "refresh",
)
_PATH = re.compile(
    r"(?:/|/login|/session/current\.json|/(?:latest|unread)\.json|"
    r"/t/[1-9][0-9]*(?:\.json|/[1-9][0-9]*)?|"
    r"/u/[A-Za-z0-9_.-]{1,60}/summary\.json|/topics/timings)"
)
Sink = Callable[[Evidence], Awaitable[None]]


class BrowserDriver:
    def __init__(
        self, profile_dir: Path, channel: str = "msedge", *,
        executable_path: Path | None = None, headless: bool = False,
    ):
        if channel not in ("msedge", "chrome", "chromium") or type(headless) is not bool:
            raise ReaderError("invalid_request")
        self.profile_dir = Path(profile_dir).resolve()
        local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")).resolve()
        defaults = [
            local / "Microsoft/Edge/User Data", local / "Google/Chrome/User Data",
            local / "Chromium/User Data",
        ]
        if sys.platform.startswith("linux"):
            roots = {Path.home() / ".config"}
            for variable in ("XDG_CONFIG_HOME", "CHROME_CONFIG_HOME"):
                value = os.environ.get(variable)
                if value and Path(value).is_absolute():
                    roots.add(Path(value))
            for root in roots:
                defaults.extend(root / name for name in (
                    "google-chrome", "google-chrome-beta", "google-chrome-unstable", "chromium",
                    "microsoft-edge", "microsoft-edge-beta", "microsoft-edge-dev",
                ))
            defaults.extend([
                Path.home() / "snap/chromium/common/chromium",
                Path.home() / ".var/app/org.chromium.Chromium/config/chromium",
                Path.home() / ".var/app/com.google.Chrome/config/google-chrome",
                Path.home() / ".var/app/com.microsoft.Edge/config/microsoft-edge",
            ])
            user_data = os.environ.get("CHROME_USER_DATA_DIR")
            if user_data and Path(user_data).is_absolute():
                defaults.append(Path(user_data))
        for default in defaults:
            default = default.resolve()
            if self.profile_dir == default or default in self.profile_dir.parents:
                raise ReaderError("invalid_request")
        if executable_path is not None:
            try:
                executable_path = Path(executable_path)
            except TypeError:
                raise ReaderError("invalid_request") from None
            if not executable_path.is_absolute():
                raise ReaderError("invalid_request")
            # Some launchers (including snap) select the app from their invoked path.
            executable_path = executable_path.absolute()
        self.executable_path = executable_path
        self.channel = channel
        self._profile = BrowserProfile(self.profile_dir)
        self._process = None
        self._intentional_close = False
        self._browser = self._context = self._page = self._playwright = None
        self._sink: Sink | None = None
        self._generation = 0
        self._requests = {}
        self._finishing = {}
        self._tasks: set[asyncio.Task] = set()
        self._restriction_tasks: set[asyncio.Task] = set()
        self._stream_ids: set[int] = set()
        self._seen_ids: set[int] = set()
        self._topic_id = None
        self._test_origin = None
        self._headless = headless

    @property
    def _origin(self):
        if self._test_origin is None:
            return ORIGIN
        parsed = urlsplit(self._test_origin)
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or not parsed.port
            or parsed.username
            or parsed.password
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise ReaderError("origin_not_allowed")
        return self._test_origin

    def set_sink(self, sink: Sink | None) -> None:
        if sink is not None and not callable(sink):
            raise ReaderError("invalid_request")
        self._generation += 1
        self._sink = sink
        # Requests retain their bounded original provenance: late restrictions remain actionable.

    @property
    def is_open(self) -> bool:
        return bool(
            self._process is not None
            and self._process.poll() is None
            and self._browser is not None
            and self._browser.is_connected()
            and self._page is not None
            and not self._page.is_closed()
        )

    def process_exited(self) -> bool:
        return bool(
            self._process is not None
            and not self._intentional_close
            and self._process.poll() is not None
        )

    def _check_open(self):
        if not self.is_open:
            code = "browser_closed"
            if self._process is not None and self._process.poll() is None:
                code = "browser_disconnected"
            raise ReaderError(code)

    def _canonical(self, url: str) -> str | None:
        if not isinstance(url, str) or len(url) > 4096:
            return None
        origin = self._origin
        if not url.startswith(origin + "/"):
            return None
        path = url[len(origin) :]
        if _PATH.fullmatch(path):
            return ORIGIN + path
        match = re.fullmatch(r"/t/([^/?#]+)/([1-9][0-9]*)(\.json|/[1-9][0-9]*)?", path)
        if match is not None:
            try:
                slug = unquote(match[1], errors="strict")
            except UnicodeError:
                return None
            if re.fullmatch(r"[\w-]{1,256}", slug):
                return f"{ORIGIN}/t/{match[2]}{match[3] or ''}"
        return None

    def _url(self, path: str) -> str:
        if not _PATH.fullmatch(path):
            raise ReaderError("origin_not_allowed")
        return self._origin + path

    def _executable(self) -> Path:
        if self.executable_path is not None:
            if self._is_executable(self.executable_path):
                return self.executable_path
            raise ReaderError("browser_missing")
        if sys.platform.startswith("linux"):
            names = {
                "msedge": ("microsoft-edge", "microsoft-edge-stable"),
                "chrome": ("google-chrome", "google-chrome-stable"),
                "chromium": ("chromium", "chromium-browser"),
            }[self.channel]
            candidates = [Path(found) for name in names if (found := shutil.which(name))]
            candidates.extend(Path(root) / name for root in ("/usr/bin", "/usr/local/bin")
                              for name in names)
            candidates.append(Path({
                "msedge": "/opt/microsoft/msedge/msedge",
                "chrome": "/opt/google/chrome/chrome",
                "chromium": "/snap/bin/chromium",
            }[self.channel]))
            for candidate in candidates:
                if self._is_executable(candidate):
                    return candidate.absolute()
            raise ReaderError("browser_missing")
        roots = [
            os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)"),
            os.environ.get("PROGRAMFILES", "C:/Program Files"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        suffix = {
            "msedge": "Microsoft/Edge/Application/msedge.exe",
            "chrome": "Google/Chrome/Application/chrome.exe",
            "chromium": "Chromium/Application/chrome.exe",
        }[self.channel]
        for root in roots:
            candidate = Path(root) / suffix
            if candidate.is_file():
                return candidate
        raise ReaderError("browser_missing")

    @staticmethod
    def _is_executable(path: Path) -> bool:
        return path.is_file() and (sys.platform == "win32" or os.access(path, os.X_OK))

    def _prepare_profile(self):
        self._profile.prepare()

    async def _launch(self):
        if self.is_open:
            return
        if self._process is not None:
            if self._process.poll() is None:
                raise ReaderError("manual_close_required")
            await self.close()
        self._prepare_profile()
        executable = self._executable()
        args = [
            str(executable),
            f"--user-data-dir={self.profile_dir}",
            "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            "about:blank",
        ]
        if self._headless:
            args.insert(-1, "--headless=new")
        self._intentional_close = False
        try:
            self._process = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._profile.record_process(self._process.pid)
            port_file = self.profile_dir / "DevToolsActivePort"
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if self._process.poll() is not None:
                    raise ReaderError("browser_start_failed")
                if port_file.is_file() and port_file.stat().st_size <= 1024:
                    lines = port_file.read_text(encoding="ascii").splitlines()
                    if (
                        len(lines) == 2
                        and lines[0].isdigit()
                        and 0 < int(lines[0]) < 65536
                        and re.fullmatch(r"/devtools/browser/[a-zA-Z0-9-]+", lines[1])
                    ):
                        break
                await asyncio.sleep(0.1)
            else:
                raise ReaderError("browser_start_failed")
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.connect_over_cdp(
                f"http://127.0.0.1:{lines[0]}", timeout=10000
            )
            if self._process.poll() is not None:
                raise ReaderError("browser_start_failed")
            self._context = self._browser.contexts[0]
            self._context.set_default_timeout(10000)
            self._context.on("request", self._on_request)
            self._context.on("response", self._on_response)
            self._context.on("requestfailed", self._on_request_failed)
            self._context.on("requestfinished", self._on_request_finished)
            self._page = (
                self._context.pages[0] if self._context.pages else await self._context.new_page()
            )
        except BaseException as exc:
            await self.close()
            if isinstance(exc, (ReaderError, asyncio.CancelledError)):
                raise
            raise ReaderError("browser_start_failed") from None

    async def open_login(self) -> None:
        await self._launch()
        await self._goto("/")

    async def _goto(self, path: str):
        url = self._url(path)
        self._check_open()
        generation, sink = self._generation, self._sink
        try:
            response = await self._page.goto(url, wait_until="domcontentloaded", timeout=15000)
            if self._canonical(self._page.url) is None:
                raise ReaderError("origin_not_allowed")
            if response is not None:
                try:
                    body = await self._passive_body(response, ORIGIN + path)
                except Exception:
                    body = None
                event = classify_response(
                    ORIGIN + path, response.status, self._safe_headers(response), body, time.time()
                )
                if event is not None:
                    await self._deliver(event, generation, sink)
                    if event.kind == "restriction":
                        raise ReaderError(event.reason)
            if response is not None and response.status >= 400:
                reason = {401: "needs_login", 403: "forbidden", 429: "rate_limited"}.get(
                    response.status,
                    "server_error" if response.status >= 500 else "response_unsupported",
                )
                raise ReaderError(reason)
        except ReaderError:
            raise
        except Exception:
            raise ReaderError("network_error") from None

    async def _read_body(self, response, limit: int, *, completed: bool = False) -> str:
        size = response.headers.get("content-length", "")
        if size.isdigit() and int(size) > limit:
            raise ReaderError("response_unsupported")
        # CDP does not retain a getResponseBody entry for a framed empty response.
        if size == "0" and completed:
            return ""
        body = await asyncio.wait_for(response.body(), timeout=5)
        if len(body) > limit:
            raise ReaderError("response_unsupported")
        return body.decode("utf-8", errors="replace")

    @staticmethod
    def _safe_headers(response) -> dict:
        return {
            key: value
            for key, value in response.headers.items()
            if key in _HEADERS and isinstance(value, str) and len(value) <= 8192
        }

    @staticmethod
    def _error_envelope(payload):
        envelope = {}
        if payload.get("error_type") == "read_only":
            envelope["error_type"] = "read_only"
        extras = payload.get("extras")
        if isinstance(extras, dict) and type(extras.get("wait_seconds")) in (int, float):
            envelope["extras"] = {"wait_seconds": extras["wait_seconds"]}
        return json.dumps(envelope)

    async def _passive_body(self, response, canonical, *, completed=False):
        if canonical == ORIGIN + "/topics/timings" or response.status != 200:
            return await self._read_body(response, _MAX_BODY, completed=completed)
        body = await self._read_body(response, _MAX_JSON, completed=completed)
        content_type = response.headers.get("content-type", "").split(";", 1)[0].lower().strip()
        if content_type == "text/html":
            return body[:_MAX_BODY]
        if content_type == "application/json":
            try:
                payload = json.loads(body)
                if isinstance(payload, dict):
                    return self._error_envelope(payload)
            except (ValueError, RecursionError):
                pass
        return body

    async def _get_json(self, path: str):
        url = self._url(path)
        self._check_open()
        generation, sink = self._generation, self._sink
        response = None
        try:
            response = await self._context.request.get(
                url, timeout=10000, max_redirects=0, headers={"Accept": "application/json"}
            )
            headers = self._safe_headers(response)
            try:
                body = await self._read_body(response, _MAX_JSON)
            except Exception:
                body = None
            payload = None
            if body is not None:
                try:
                    payload = json.loads(body)
                except (ValueError, RecursionError):
                    pass
            classification_body = body
            if body is not None and len(body) > _MAX_BODY and isinstance(payload, dict):
                # Topic JSON is larger; only a bounded error envelope belongs in evidence parsing.
                classification_body = self._error_envelope(payload)
            event = classify_response(
                ORIGIN + path, response.status, headers, classification_body, time.time()
            )
            if event is not None:
                await self._deliver(event, generation, sink)
                if event.kind == "restriction":
                    raise ReaderError(event.reason)
            if response.status != 200 or body is None:
                raise ReaderError("response_unsupported")
            if "application/json" not in headers.get("content-type", "").lower():
                raise ReaderError("response_unsupported")
            if payload is None:
                raise ReaderError("adapter_unsupported")
            return payload
        except ReaderError:
            raise
        except Exception:
            await self._deliver(
                Evidence("network_error", at=time.time(), reason="network_error"), generation, sink
            )
            raise ReaderError("network_error") from None
        finally:
            if response is not None:
                try:
                    await asyncio.wait_for(response.dispose(), timeout=2)
                except Exception:
                    pass

    async def identity(self) -> Identity:
        return parse_identity(await self._get_json("/session/current.json"))

    async def topics(self, options: RunOptions):
        options.validate()
        return parse_topics(await self._get_json(f"/{options.source}.json"), options.category_ids)

    async def open_topic(self, topic_id: int, post_number: int = 1) -> None:
        if not all(type(value) is int and 0 < value < 2**63 for value in (topic_id, post_number)):
            raise ReaderError("invalid_request")
        payload = await self._get_json(f"/t/{topic_id}.json")
        metadata = parse_topic(payload)
        if metadata["topic_id"] != topic_id:
            raise ReaderError("adapter_unsupported")
        omitted = any(
            scope.get(key)
            for scope in (payload, payload["post_stream"])
            for key in ("gaps", "filter", "filters", "user_filters", "isMegaTopic", "is_mega_topic")
        )
        self._stream_ids = set(metadata["stream_ids"]) if not omitted else set()
        self._seen_ids = set()
        self._topic_id = topic_id
        await self._goto(f"/t/{topic_id}/{post_number}")

    async def snapshot(self) -> PageSnapshot:
        self._check_open()
        if self._canonical(self._page.url) is None:
            raise ReaderError("origin_not_allowed")
        try:
            probe = Path(__file__).with_name("page_probe.js").read_text(encoding="ascii")
            data = await self._page.evaluate(probe)
            identity = None
            if data["identity"] is not None:
                try:
                    identity = parse_identity(data["identity"])
                except ReaderError:
                    pass
            topic = data["topic_id"]
            if topic is not None and topic == self._topic_id:
                self._seen_ids.update(data["visible_ids"])
            complete = bool(
                topic == self._topic_id and self._stream_ids and self._stream_ids <= self._seen_ids
            )
            return PageSnapshot(
                topic,
                tuple(sorted(set(data["visible_posts"]))),
                tuple(sorted(set(data["unread_posts"]))),
                data["marker_supported"],
                data["at_bottom"],
                complete,
                data["visibility"],
                identity,
            )
        except ReaderError:
            raise
        except Exception:
            raise ReaderError("adapter_unsupported") from None

    async def scroll(self) -> None:
        self._check_open()
        if self._canonical(self._page.url) is None:
            raise ReaderError("origin_not_allowed")
        try:
            await self._page.evaluate("() => window.scrollBy(0, Math.max(1, innerHeight * 0.8))")
        except Exception:
            raise ReaderError("browser_disconnected") from None

    async def blank(self) -> None:
        if self._process is None or self._process.poll() is not None:
            return
        self._check_open()
        try:
            await asyncio.wait_for(
                self._page.goto("about:blank", wait_until="commit", timeout=4500), timeout=5
            )
            if self._page.url != "about:blank":
                raise ReaderError("browser_unresponsive")
        except Exception:
            raise ReaderError("browser_unresponsive") from None

    async def summary(self, identity: Identity, now: float) -> dict:
        if await self.identity() != identity:
            raise ReaderError("identity_mismatch")
        payload = await self._get_json(f"/u/{identity.username}/summary.json")
        return parse_summary(payload, identity, now)

    async def restart(self) -> None:
        await self.close()
        await self._launch()

    async def diagnostic_action(self, action: str) -> None:
        if action not in ("refresh", "new_tab", "restart"):
            raise ReaderError("invalid_action")
        if action == "restart":
            await self.restart()
            return
        self._check_open()
        url = self._page.url
        canonical = self._canonical(url)
        if canonical is None:
            raise ReaderError("origin_not_allowed")
        if action == "new_tab":
            old_page = self._page
            await self.blank()
            self._page = await self._context.new_page()
            await old_page.close()
        await self._goto(canonical[len(ORIGIN) :])

    def _on_request(self, request):
        canonical = self._canonical(request.url)
        if (
            canonical is None or self._sink is None
            or len(self._requests) + len(self._tasks) >= 2048
        ):
            return
        if request.method != "GET" and not (
            request.method == "POST" and canonical == ORIGIN + "/topics/timings"
        ):
            return
        timing = (
            parse_timing_request(canonical, request.method, request.post_data)
            if request.method == "POST"
            else None
        )
        self._requests[id(request)] = (
            request,
            canonical,
            timing,
            self._generation,
            self._sink,
            time.monotonic(),
        )

    def _on_response(self, response):
        metadata = self._requests.pop(id(response.request), None)
        if metadata is not None and metadata[0] is response.request:
            preliminary = classify_response(
                metadata[1], response.status, self._safe_headers(response), None, time.time(),
                metadata[2], (time.monotonic() - metadata[5]) * 1000,
            )
            delivery = None
            if preliminary is not None and preliminary.kind == "restriction":
                # Header-known restrictions must survive body cancellation and close.
                delivery = self._schedule(
                    self._deliver(preliminary, metadata[3], metadata[4]), restriction=True
                )
            else:
                preliminary = None
            if len(self._tasks) >= 64:
                return
            finished = asyncio.get_running_loop().create_future()
            self._finishing[id(response.request)] = finished
            self._schedule(
                self._observe_response(response, metadata, finished, preliminary, delivery)
            )

    def _on_request_finished(self, request):
        finished = self._finishing.pop(id(request), None)
        if finished is not None and not finished.done():
            finished.set_result(True)

    def _on_request_failed(self, request):
        finished = self._finishing.pop(id(request), None)
        if finished is not None and not finished.done():
            finished.set_result(False)
        metadata = self._requests.pop(id(request), None)
        if metadata is not None and metadata[0] is request:
            self._schedule(
                self._deliver(
                    Evidence("network_error", at=time.time(), reason="network_error"),
                    metadata[3],
                    metadata[4],
                )
            )

    def _schedule(self, coroutine, *, restriction=False):
        if not restriction and len(self._tasks) >= 64:
            coroutine.close()
            return
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        if restriction:
            self._restriction_tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task):
        self._tasks.discard(task)
        self._restriction_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def _observe_response(
        self, response, metadata, finished, preliminary=None, delivery=None
    ):
        _, canonical, timing, generation, sink, started = metadata
        try:
            if delivery is not None:
                await asyncio.shield(delivery)
            try:
                completed = False
                if response.headers.get("content-length") == "0":
                    completed = await asyncio.wait_for(finished, timeout=5)
                    if not completed:
                        raise ReaderError("response_unsupported")
                body = await self._passive_body(response, canonical, completed=completed)
            except Exception:
                body = None
            event = classify_response(
                canonical,
                response.status,
                self._safe_headers(response),
                body,
                time.time(),
                timing,
                (time.monotonic() - started) * 1000,
            )
            if event is not None and (
                preliminary is None
                or (event.reason, event.wait_seconds)
                != (preliminary.reason, preliminary.wait_seconds)
            ):
                await self._deliver(event, generation, sink)
        except Exception:
            await self._deliver(
                Evidence("network_error", at=time.time(), reason="network_error"), generation, sink
            )
        finally:
            self._finishing.pop(id(response.request), None)

    async def _deliver(self, event, generation, sink):
        current = generation == self._generation and sink is self._sink
        if sink is not None and (current or event.kind == "restriction"):
            try:
                # Keep the caller task: restriction handling may cancel other coordinator tasks.
                async with asyncio.timeout(10):
                    await sink(event)
            except Exception:
                pass

    async def _drain(self):
        pending = tuple(self._tasks)
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=16)
            except TimeoutError:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

    async def close(self) -> None:
        self._intentional_close = True
        self._requests.clear()
        restrictions = tuple(
            task for task in self._restriction_tasks if task is not asyncio.current_task()
        )
        process = self._process
        try:
            if restrictions:
                await asyncio.wait(restrictions, timeout=1)
            pending = self._cancel_observers()
            if pending:
                await asyncio.wait(pending, timeout=1)
            if self._browser is not None and self._browser.is_connected():
                try:
                    async with asyncio.timeout(0.75):
                        session = await self._browser.new_browser_cdp_session()
                        await session.send("Browser.close")
                except Exception:
                    pass
            await self._wait_process(process, 0.25)
        finally:
            self._cancel_observers()
            # Even caller cancellation must not strand a live owned process/profile endpoint.
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                    await self._wait_process(process, 0.75)
                    if process.poll() is None:
                        process.kill()
                        await self._wait_process(process, 0.25)
                except OSError:
                    pass
            if self._playwright is not None:
                try:
                    async with asyncio.timeout(0.75):
                        await self._playwright.stop()
                except Exception:
                    pass
            self._browser = self._context = self._page = self._playwright = None
            if process is None or process.poll() is not None:
                if process is not None:
                    self._profile.release_after_exit()
                self._process = None
        if self._process is not None:
            raise ReaderError("manual_close_required")

    def _cancel_observers(self):
        for future in tuple(self._finishing.values()):
            future.cancel()
        self._finishing.clear()
        pending = tuple(task for task in self._tasks if task is not asyncio.current_task())
        for task in pending:
            task.cancel()
        return pending

    @staticmethod
    async def _wait_process(process, seconds):
        deadline = time.monotonic() + seconds
        while process is not None and process.poll() is None and time.monotonic() < deadline:
            await asyncio.sleep(0.025)
