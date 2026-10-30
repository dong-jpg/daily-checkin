"""Opt-in Turnstile clients with bounded polling and a durable shared budget."""

import asyncio
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx

from .models import Challenge, CheckinError, SiteConfig
from .locking import BusyError, ProcessLock
from .storage import ensure_private_directory

_TIMEOUT = 120.0
_BUSY_ATTEMPTS = 3
_BUDGET_LOCK_WAIT = 10.0
_CLEANUP_TIMEOUT = 2.0
_CANCEL_GRACE = 0.1
_MAX_RESPONSE_BYTES = 128 * 1024
_KEY_ENV = {"solverq": "DAILY_CHECKIN_SOLVERQ_KEY", "pigeon": "DAILY_CHECKIN_PIGEON_KEY"}
_BASE = {"solverq": "https://solver.000.moe", "pigeon": "https://cloudflare.pigeonw.com"}
_INTERVAL = {"solverq": 3, "pigeon": 1}
_BUSY = {"ERROR_NO_SLOT_AVAILABLE", "ERROR_SERVICE_UNAVAILABLE", "ERROR_SERVER_BUSY", "ERROR_BUSY",
         "ERROR_CONCURRENCY_LIMIT", "ERROR_RATE_LIMIT", "NO_SLOT_AVAILABLE", "BUSY", "SERVICE_UNAVAILABLE"}
_AUTH = {"ERROR_KEY_DOES_NOT_EXIST", "ERROR_WRONG_USER_KEY", "ERROR_INVALID_KEY", "ERROR_KEY_DENIED_ACCESS",
         "ERROR_ACCOUNT_EXPIRED", "INVALID_KEY", "KEY_DOES_NOT_EXIST"}
_QUOTA = {"ERROR_ZERO_BALANCE", "ERROR_DAILY_LIMIT", "ERROR_DAILY_LIMIT_EXCEEDED", "ZERO_BALANCE",
          "INSUFFICIENT_BALANCE", "DAILY_LIMIT"}
_UNSUPPORTED = {"ERROR_TASK_NOT_SUPPORTED", "ERROR_WRONG_PAGEURL", "ERROR_WRONG_CAPTCHA_ID"}


class _SolverError(CheckinError):
    """Only locally constructed, fixed-text errors may cross the worker boundary."""


def _fail(state="needs_verification", message="The verification service did not return a usable token.",
          retry_after=None) -> CheckinError:
    return _SolverError(state, message, retry_after)


def _limit() -> int:
    value = os.environ.get("DAILY_CHECKIN_SOLVER_DAILY_LIMIT", "20")
    if not re.fullmatch(r"[0-9]{1,5}", value) or int(value) > 10000:
        return 0
    return int(value)


def _text(value: object, *, maximum: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= maximum and not any(
        ord(char) < 32 or ord(char) == 127 for char in value
    ) and value == value.strip()


def _budget_day() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _until_next_day() -> int:
    now = datetime.now(timezone.utc)
    tomorrow = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), timezone.utc)
    return max(1, math.ceil((tomorrow - now).total_seconds()))


class _Busy(Exception):
    def __init__(self, retry_after=None):
        self.retry_after = retry_after


def _consume_task(task):
    if not task.cancelled():
        task.exception()


async def _bounded(awaitable, timeout: float, *, cancel_grace=_CANCEL_GRACE):
    task = asyncio.create_task(awaitable)
    task.add_done_callback(_consume_task)
    try:
        done, _ = await asyncio.wait({task}, timeout=max(0, timeout))
    except BaseException:
        task.cancel()
        await asyncio.wait({task}, timeout=cancel_grace)
        raise
    if not done:
        task.cancel()
        await asyncio.wait({task}, timeout=cancel_grace)
        raise TimeoutError
    return task.result()


async def _finish_cleanup(operation, *, preserve_error=False):
    try:
        await _bounded(operation(), _CLEANUP_TIMEOUT)
    except Exception:
        if not preserve_error:
            raise _fail("needs_verification", "The verification service cleanup could not be completed.") from None


async def _settle_loop(loop):
    pending = asyncio.all_tasks(loop) - {asyncio.current_task()}
    for task in pending:
        task.cancel()
        task.add_done_callback(_consume_task)
    if pending:
        _, remaining = await asyncio.wait(pending, timeout=_CLEANUP_TIMEOUT)
        for task in remaining:
            task.cancel()
    await _finish_cleanup(loop.shutdown_asyncgens)


class SolverService:
    def __init__(self, data_dir: Path, *, client=None, clock=None, sleep=None):
        self.data_dir = Path(data_dir)
        self._budget_dir = self.data_dir / "solver-budget"
        self._budget_path = self._budget_dir / "budget.sqlite3"
        self._budget_lock_path = self.data_dir / "solver-budget.lock"
        self._client = client
        self._clock = clock or time.monotonic
        self._sleep = sleep
        try:
            with self._budget_guard():
                if self._budget_dir.is_symlink():
                    raise OSError
                ensure_private_directory(self._budget_dir)
        except Exception:
            raise _fail("needs_verification", "The private verification budget is unavailable.") from None

    @contextmanager
    def _budget_guard(self):
        # ACL scans and SQLite journal creation/removal share one gate. Keep
        # it outside the scanned directory and never hold it during HTTP.
        lock = ProcessLock(self._budget_lock_path)
        deadline = time.monotonic() + _BUDGET_LOCK_WAIT
        while True:
            try:
                lock.__enter__()
                break
            except BusyError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _fail("needs_verification", "The private verification budget is unavailable.") from None
                # Filesystem contenders use real time, not the injected HTTP
                # polling clock, which may advance without yielding CPU time.
                time.sleep(min(0.025, remaining))
        try:
            yield
        finally:
            lock.__exit__(None, None, None)

    def public_status(self) -> dict:
        return {
            "solverq_configured": bool(os.environ.get(_KEY_ENV["solverq"], "").strip()),
            "pigeon_configured": bool(os.environ.get(_KEY_ENV["pigeon"], "").strip()),
            "limit": _limit(),
        }

    def _reserve(self) -> None:
        limit = _limit()
        if limit <= 0:
            raise _fail("rate_limited", "The daily verification budget is exhausted.", _until_next_day())
        try:
            with self._budget_guard():
                path = self._budget_path
                if path.is_symlink():
                    raise OSError
                db = sqlite3.connect(path, timeout=10)
                try:
                    if os.name != "nt":
                        path.chmod(0o600)
                    db.execute("CREATE TABLE IF NOT EXISTS solver_budget (day TEXT PRIMARY KEY, used INTEGER NOT NULL)")
                    db.execute("BEGIN IMMEDIATE")
                    day = _budget_day()
                    row = db.execute("SELECT used FROM solver_budget WHERE day = ?", (day,)).fetchone()
                    if row is not None and (type(row[0]) is not int or row[0] < 0):
                        raise sqlite3.DatabaseError
                    if row is not None and row[0] >= limit:
                        raise _fail("rate_limited", "The daily verification budget is exhausted.", _until_next_day())
                    db.execute("INSERT INTO solver_budget (day, used) VALUES (?, 1) "
                               "ON CONFLICT(day) DO UPDATE SET used = used + 1", (day,))
                    db.commit()
                finally:
                    db.close()
        except CheckinError:
            raise
        except Exception:
            raise _fail("needs_verification", "The private verification budget is unavailable.") from None

    def _challenge_payload(self, site: SiteConfig, challenge: Challenge) -> dict:
        try:
            target = urlsplit(challenge.url)
            origin = urlsplit(site.origin)
            if (target.scheme != "https" or target.username is not None or target.password is not None
                    or (target.scheme, target.hostname, target.port) != (origin.scheme, origin.hostname, origin.port)
                    or not target.hostname or not _text(challenge.sitekey, maximum=512)
                    or any(ord(char) < 32 for char in challenge.url)):
                raise ValueError
            url = urlunsplit((target.scheme, target.netloc, target.path or "/", "", ""))
            metadata = {}
            for name in ("action", "cdata"):
                value = getattr(challenge, name)
                if value is not None:
                    if not _text(value, maximum=2048):
                        raise ValueError
                    metadata[name] = value
        except (ValueError, AttributeError, TypeError):
            raise _fail("unsupported", "The verification challenge is not supported.") from None
        if site.solver == "solverq":
            task = {"type": "TurnstileTaskProxyless", "websiteURL": url, "websiteKey": challenge.sitekey}
            if metadata:
                task["metadata"] = metadata
            return {"task": task}
        return {"url": url, "sitekey": challenge.sitekey, **metadata}

    def _remaining(self, deadline: float) -> float:
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise _fail("needs_verification", "The verification service timed out.")
        return remaining

    async def _wait(self, delay: float, deadline: float) -> None:
        remaining = self._remaining(deadline)
        if self._sleep is None:
            await asyncio.sleep(min(delay, remaining))
        else:
            self._sleep(min(delay, remaining))
            await asyncio.sleep(0)
        self._remaining(deadline)

    def _busy_delay(self, retry_after: int | None, interval: int, deadline: float) -> float:
        delay = retry_after or interval
        if delay >= deadline - self._clock():
            raise _fail("rate_limited", "The verification service is busy.", math.ceil(delay))
        return delay

    @staticmethod
    def _retry_after(response) -> int | None:
        value = response.headers.get("retry-after", "")
        if re.fullmatch(r"[0-9]{1,10}", value):
            return max(1, min(2**31 - 1, int(value)))
        try:
            stamp = parsedate_to_datetime(value)
            if stamp.tzinfo is not None:
                seconds = math.ceil((stamp - datetime.now(timezone.utc)).total_seconds())
                return min(2**31 - 1, max(1, seconds))
        except (ValueError, TypeError, OverflowError):
            return None
        return None

    @staticmethod
    def _provider_error(body: dict) -> None:
        error_id = body.get("errorId")
        if error_id is not None and (type(error_id) is not int or error_id != 0):
            code = body.get("errorCode")
        elif body.get("success") is False or body.get("status") in ("error", "failed"):
            code = body.get("errorCode", body.get("code", body.get("error")))
        else:
            return
        code = code.upper() if isinstance(code, str) else ""
        if code in _AUTH:
            raise _fail("needs_verification", "The verification service credentials were rejected.")
        if code in _QUOTA:
            raise _fail("rate_limited", "The verification service quota is unavailable.", _until_next_day())
        if code in _BUSY:
            raise _Busy()
        if code in _UNSUPPORTED:
            raise _fail("unsupported", "The verification service does not support this challenge.")
        raise _fail()

    async def _request(self, client, provider: str, method: str, endpoint: str, *, deadline: float,
                       key: str, body=None, params=None) -> dict:
        remaining = self._remaining(deadline)
        kwargs = {"timeout": min(15, remaining), "follow_redirects": False,
                  "headers": {"Accept-Encoding": "identity"}}
        if provider == "pigeon":
            kwargs["headers"]["Authorization"] = "Bearer " + key
        if body is not None:
            kwargs["json"] = body
        if params is not None:
            kwargs["params"] = params
        manager = None
        entered = False

        async def read_response():
            nonlocal manager, entered
            manager = client.stream(method, _BASE[provider] + endpoint, **kwargs)
            response = await manager.__aenter__()
            entered = True
            if response.status_code in {401, 403}:
                raise _fail("needs_verification", "The verification service credentials were rejected.")
            if response.status_code == 402:
                raise _fail("rate_limited", "The verification service quota is unavailable.", _until_next_day())
            retry_after = self._retry_after(response)
            if response.status_code in {429, 503} and retry_after is not None:
                if retry_after >= deadline - self._clock():
                    raise _Busy(retry_after)
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise _fail()
            length = response.headers.get("content-length", "")
            if re.fullmatch(r"[0-9]{1,20}", length) and int(length) > _MAX_RESPONSE_BYTES:
                raise _fail()
            content = bytearray()
            # The raw public stream avoids eager reads and implicit, unbounded
            # response cleanup. Compression is not accepted for these small JSON bodies.
            async for chunk in response.stream:
                self._remaining(deadline)
                if len(content) + len(chunk) > _MAX_RESPONSE_BYTES:
                    raise _fail()
                content.extend(chunk)
            self._remaining(deadline)
            return self._response_payload(response, content)

        try:
            return await _bounded(read_response(), remaining)
        except (_SolverError, _Busy):
            raise
        except TimeoutError:
            raise _fail("needs_verification", "The verification service timed out.") from None
        except Exception:
            raise _fail("needs_verification", "The verification service request could not be completed.") from None
        finally:
            if entered:
                await _finish_cleanup(lambda: manager.__aexit__(None, None, None),
                                      preserve_error=sys.exc_info()[0] is not None)

    def _response_payload(self, response, content: bytes | bytearray) -> dict:
        if response.status_code in {401, 403}:
            raise _fail("needs_verification", "The verification service credentials were rejected.")
        if response.status_code == 402:
            raise _fail("rate_limited", "The verification service quota is unavailable.", _until_next_day())
        try:
            payload = json.loads(content)
        except Exception:
            payload = None
        if isinstance(payload, dict):
            try:
                self._provider_error(payload)
            except _Busy:
                raise _Busy(self._retry_after(response)) from None
        if response.status_code in {429, 503}:
            raise _Busy(self._retry_after(response))
        if response.status_code != 200 or not isinstance(payload, dict):
            raise _fail()
        if type(payload.get("errorId")) is not int or payload["errorId"] != 0:
            raise _fail()
        return payload

    async def _create(self, client, site: SiteConfig, payload: dict, key: str, deadline: float):
        provider = site.solver
        body = {"clientKey": key, **payload} if provider == "solverq" else payload
        for attempt in range(_BUSY_ATTEMPTS):
            self._remaining(deadline)
            # A failed or busy create is still a reserved attempt; no automatic refunds.
            self._reserve()
            try:
                data = await self._request(client, provider, "POST",
                                           "/createTask" if provider == "solverq" else "/turnstile",
                                           deadline=deadline, key=key, body=body)
                task_id = data.get("taskId")
                if not (type(task_id) is int and task_id > 0 or isinstance(task_id, str)
                        and re.fullmatch(r"[A-Za-z0-9_-]{1,200}", task_id)):
                    raise _fail()
                return task_id
            except _Busy as error:
                if attempt + 1 == _BUSY_ATTEMPTS:
                    raise _fail("rate_limited", "The verification service is busy.", error.retry_after) from None
                await self._wait(self._busy_delay(error.retry_after, _INTERVAL[provider], deadline), deadline)
        raise _fail()

    async def _poll(self, client, provider: str, task_id, key: str, deadline: float) -> str:
        busy_count = 0
        delay = _INTERVAL[provider]
        for _ in range(math.ceil(_TIMEOUT / _INTERVAL[provider])):
            await self._wait(delay, deadline)
            try:
                if provider == "solverq":
                    data = await self._request(client, provider, "POST", "/getTaskResult", deadline=deadline,
                                               key=key, body={"clientKey": key, "taskId": task_id})
                else:
                    data = await self._request(client, provider, "GET", "/result", deadline=deadline,
                                               key=key, params={"id": task_id})
            except _Busy as error:
                busy_count += 1
                if busy_count >= _BUSY_ATTEMPTS:
                    raise _fail("rate_limited", "The verification service is busy.", error.retry_after) from None
                delay = self._busy_delay(error.retry_after, _INTERVAL[provider], deadline)
                continue
            delay = _INTERVAL[provider]
            if data.get("status") == "ready":
                solution = data.get("solution")
                token = solution.get("token") if isinstance(solution, dict) else None
                if not _text(token, maximum=32768) or any(char.isspace() for char in token):
                    raise _fail()
                return token
            if data.get("status") not in ("processing", "queued", "pending"):
                raise _fail()
        raise _fail("needs_verification", "The verification service timed out.")

    def solve(self, site: SiteConfig, challenge: Challenge) -> str:
        provider = site.solver
        if provider == "none":
            raise _fail("needs_verification", "Automatic verification is disabled for this site.")
        if provider not in _KEY_ENV:
            raise _fail("unsupported", "The selected verification service is not supported.")
        key = os.environ.get(_KEY_ENV[provider], "")
        if not _text(key, maximum=4096):
            raise _fail("needs_verification", "The verification service is not configured.")
        payload = self._challenge_payload(site, challenge)
        deadline = self._clock() + _TIMEOUT
        return self._run_worker(lambda: self._solve_async(site, payload, key, deadline), deadline)

    async def _solve_async(self, site, payload, key, deadline):
        client = None
        try:
            client = self._client() if self._client is not None else httpx.AsyncClient(
                follow_redirects=False, trust_env=False, timeout=15,
            )
            task_id = await self._create(client, site, payload, key, deadline)
            return await self._poll(client, site.solver, task_id, key, deadline)
        finally:
            if client is not None:
                await _finish_cleanup(client.aclose, preserve_error=sys.exc_info()[0] is not None)

    def _run_worker(self, operation, deadline):
        outcome, control = {}, {}
        finished, cancelled = threading.Event(), threading.Event()

        async def supervise():
            remaining = self._remaining(deadline)
            return await _bounded(operation(), remaining,
                                  cancel_grace=2 * _CLEANUP_TIMEOUT + _CANCEL_GRACE)

        def worker_main():
            loop = None
            try:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                # Only fixed application errors leave this private loop, never
                # arbitrary exception text from network/background callbacks.
                loop.set_exception_handler(lambda *_: None)
                task = loop.create_task(supervise())
                control.update(loop=loop, task=task)
                if cancelled.is_set():
                    task.cancel()
                outcome["result"] = loop.run_until_complete(task)
            except BaseException as error:
                outcome["error"] = error
            finally:
                try:
                    if loop is not None:
                        try:
                            loop.run_until_complete(_settle_loop(loop))
                        finally:
                            try:
                                loop.close()
                            finally:
                                asyncio.set_event_loop(None)
                except BaseException:
                    outcome.setdefault("error", _fail("needs_verification",
                                       "The verification service cleanup could not be completed."))
                finally:
                    finished.set()

        try:
            worker = threading.Thread(target=worker_main, name="daily-checkin-solver", daemon=False)
            worker.start()
        except Exception:
            raise _fail("needs_verification", "The verification service worker could not be started.") from None
        try:
            finished.wait()
        except BaseException:
            cancelled.set()
            if "loop" in control:
                try:
                    control["loop"].call_soon_threadsafe(control["task"].cancel)
                except RuntimeError:
                    pass
            finished.wait()
            raise
        finally:
            worker.join()
        error = outcome.get("error")
        if isinstance(error, _SolverError):
            raise error from None
        if error is not None:
            raise _fail("needs_verification", "The verification service request could not be completed.") from None
        return outcome["result"]
