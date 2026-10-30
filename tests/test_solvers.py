import json
import multiprocessing
import os
import sqlite3
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from threading import Event
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from daily_checkin.models import Challenge, CheckinError, SiteConfig

KEYS = ("DAILY_CHECKIN_SOLVERQ_KEY", "DAILY_CHECKIN_PIGEON_KEY", "DAILY_CHECKIN_SOLVER_DAILY_LIMIT")
CHALLENGE = Challenge("https://site.example.test/check-in", "synthetic-sitekey", "checkin", "opaque-fixture")


@pytest.fixture(autouse=True)
def no_user_solver_keys(monkeypatch):
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class Client:
    def __init__(self, *responses):
        self.responses = deque(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        assert self.responses, "Unexpected HTTP call; real networking is forbidden"
        response = self.responses.popleft()
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx.Response):
            return response
        return httpx.Response(200, json=response)


def solver_for(tmp_path, *responses, clock=None):
    from daily_checkin.solvers import SolverService

    client = Client(*responses)
    clock = clock or Clock()
    service = SolverService(tmp_path, client=client, clock=clock, sleep=clock.sleep)
    return service, client, clock


def site(solver="solverq"):
    return SiteConfig("fixture", "Synthetic site", "https://site.example.test", solver=solver)


def enabled(monkeypatch, solver="solverq"):
    key = "DAILY_CHECKIN_SOLVERQ_KEY" if solver == "solverq" else "DAILY_CHECKIN_PIGEON_KEY"
    monkeypatch.setenv(key, "synthetic-provider-secret")


def q_created(task=123):
    return {"errorId": 0, "taskId": task}


def q_ready(token="one-use-fixture-token"):
    return {"errorId": 0, "status": "ready", "solution": {"token": token}}


def budget_path(data_dir):
    return data_dir / "solver-budget" / "budget.sqlite3"


def test_disabled_solver_does_not_call_network_or_consume_budget(tmp_path, monkeypatch):
    enabled(monkeypatch)
    service, client, _ = solver_for(tmp_path)
    with pytest.raises(CheckinError) as error:
        service.solve(site("none"), CHALLENGE)
    assert error.value.state == "needs_verification"
    assert client.calls == []
    assert not budget_path(tmp_path).exists()


@pytest.mark.parametrize("provider", ["solverq", "pigeon"])
def test_missing_key_is_not_a_network_request(tmp_path, provider):
    service, client, _ = solver_for(tmp_path)
    with pytest.raises(CheckinError) as error:
        service.solve(site(provider), CHALLENGE)
    assert error.value.state == "needs_verification"
    assert client.calls == []


def test_public_status_never_discloses_keys(tmp_path, monkeypatch):
    enabled(monkeypatch)
    service, _, _ = solver_for(tmp_path)
    assert service.public_status() == {"solverq_configured": True, "pigeon_configured": False, "limit": 20}
    assert "synthetic-provider-secret" not in json.dumps(service.public_status())


def test_solverq_uses_documented_body_and_three_second_polling(tmp_path, monkeypatch):
    enabled(monkeypatch)
    service, client, clock = solver_for(tmp_path, q_created(), {"errorId": 0, "status": "processing"}, q_ready())
    assert service.solve(site(), CHALLENGE) == "one-use-fixture-token"
    method, url, kwargs = client.calls[0]
    assert (method, url) == ("POST", "https://solver.000.moe/createTask")
    assert kwargs["json"] == {"clientKey": "synthetic-provider-secret", "task": {
        "type": "TurnstileTaskProxyless", "websiteURL": CHALLENGE.url, "websiteKey": CHALLENGE.sitekey,
        "metadata": {"action": "checkin", "cdata": "opaque-fixture"},
    }}
    assert all(call[1] == "https://solver.000.moe/getTaskResult" for call in client.calls[1:])
    assert client.calls[1][2]["json"] == {"clientKey": "synthetic-provider-secret", "taskId": 123}
    assert clock.sleeps == [3, 3]
    assert all(call[2]["follow_redirects"] is False for call in client.calls)
    assert all(0 < call[2]["timeout"] <= 120 for call in client.calls)


def test_pigeon_uses_bearer_key_json_and_get_result(tmp_path, monkeypatch):
    enabled(monkeypatch, "pigeon")
    service, client, clock = solver_for(tmp_path, {"errorId": 0, "taskId": "task-fixture"},
                                         {"errorId": 0, "status": "processing"},
                                         {"errorId": 0, "status": "ready",
                                          "solution": {"token": "pigeon-fixture-token"}})
    assert service.solve(site("pigeon"), CHALLENGE) == "pigeon-fixture-token"
    assert client.calls[0][:2] == ("POST", "https://cloudflare.pigeonw.com/turnstile")
    assert client.calls[0][2]["json"] == {
        "url": CHALLENGE.url, "sitekey": CHALLENGE.sitekey, "action": "checkin", "cdata": "opaque-fixture",
    }
    assert client.calls[1][:2] == ("GET", "https://cloudflare.pigeonw.com/result")
    assert client.calls[1][2]["params"] == {"id": "task-fixture"}
    assert all(call[2]["headers"]["Authorization"] == "Bearer synthetic-provider-secret" for call in client.calls)
    assert all("synthetic-provider-secret" not in call[1] for call in client.calls)
    assert clock.sleeps == [1, 1]


def test_metadata_omits_empty_optional_fields(tmp_path, monkeypatch):
    enabled(monkeypatch)
    service, client, _ = solver_for(tmp_path, q_created(), q_ready())
    service.solve(site(), Challenge(CHALLENGE.url, CHALLENGE.sitekey))
    assert client.calls[0][2]["json"]["task"] == {
        "type": "TurnstileTaskProxyless", "websiteURL": CHALLENGE.url, "websiteKey": CHALLENGE.sitekey,
    }


def test_target_query_and_fragment_never_reach_the_solver(tmp_path, monkeypatch):
    enabled(monkeypatch)
    service, client, _ = solver_for(tmp_path, q_created(), q_ready())
    service.solve(site(), replace(CHALLENGE, url=CHALLENGE.url + "?token=target-secret#session-secret"))
    payload = json.dumps(client.calls[0][2]["json"])
    assert "target-secret" not in payload
    assert "session-secret" not in payload
    assert client.calls[0][2]["json"]["task"]["websiteURL"] == CHALLENGE.url


@pytest.mark.parametrize("challenge", [
    replace(CHALLENGE, url="https://other.example.test/checkin"),
    replace(CHALLENGE, url="https://user:secret@site.example.test/checkin"),
    replace(CHALLENGE, url="file:///private/session"),
    replace(CHALLENGE, sitekey=""),
    replace(CHALLENGE, action="bad\r\nvalue"),
])
def test_unsafe_challenge_is_rejected_before_budget_and_network(tmp_path, monkeypatch, challenge):
    enabled(monkeypatch)
    service, client, _ = solver_for(tmp_path)
    with pytest.raises(CheckinError):
        service.solve(site(), challenge)
    assert client.calls == []
    assert not budget_path(tmp_path).exists()


@pytest.mark.parametrize("error_code", [
    "ERROR_KEY_DOES_NOT_EXIST", "ERROR_ZERO_BALANCE", "ERROR_DAILY_LIMIT_EXCEEDED", "ERROR_TASK_NOT_SUPPORTED",
])
def test_solverq_http_200_fatal_errors_do_not_retry(tmp_path, monkeypatch, error_code):
    enabled(monkeypatch)
    service, client, _ = solver_for(tmp_path, {
        "errorId": 1, "errorCode": error_code,
        "errorDescription": "synthetic-provider-secret https://private.test/?token=secret",
    })
    with pytest.raises(CheckinError) as error:
        service.solve(site(), CHALLENGE)
    assert len(client.calls) == 1
    assert "synthetic-provider-secret" not in str(error.value)
    assert "private.test" not in str(error.value)
    assert error_code not in str(error.value)


@pytest.mark.parametrize("provider", ["solverq", "pigeon"])
@pytest.mark.parametrize("status", [401, 402, 403])
def test_provider_http_auth_and_balance_errors_are_terminal(tmp_path, monkeypatch, provider, status):
    enabled(monkeypatch, provider)
    service, client, _ = solver_for(tmp_path, httpx.Response(status, json={"error": "synthetic-provider-secret"}))
    with pytest.raises(CheckinError):
        service.solve(site(provider), CHALLENGE)
    assert len(client.calls) == 1


@pytest.mark.parametrize("body", [
    {"errorId": 1, "errorCode": "INVALID_KEY"},
    {"status": "error", "error": "INVALID_KEY"},
    {"success": False, "code": "INSUFFICIENT_BALANCE"},
])
def test_pigeon_json_fatal_errors_do_not_retry(tmp_path, monkeypatch, body):
    enabled(monkeypatch, "pigeon")
    service, client, _ = solver_for(tmp_path, body)
    with pytest.raises(CheckinError):
        service.solve(site("pigeon"), CHALLENGE)
    assert len(client.calls) == 1


def test_busy_retries_are_bounded_and_each_create_reserves_budget(tmp_path, monkeypatch):
    enabled(monkeypatch)
    busy = {"errorId": 1, "errorCode": "ERROR_NO_SLOT_AVAILABLE"}
    service, client, clock = solver_for(tmp_path, busy, busy, busy, q_created())
    with pytest.raises(CheckinError) as error:
        service.solve(site(), CHALLENGE)
    assert error.value.state == "rate_limited"
    assert len(client.calls) == 3
    assert clock.sleeps == [3, 3]
    with sqlite3.connect(budget_path(tmp_path)) as db:
        assert db.execute("SELECT SUM(used) FROM solver_budget").fetchone()[0] == 3


def test_retry_after_is_honored_without_replaying_an_accepted_task(tmp_path, monkeypatch):
    enabled(monkeypatch)
    service, client, clock = solver_for(tmp_path, q_created(), httpx.Response(429, headers={"Retry-After": "9"}),
                                         q_ready())
    assert service.solve(site(), CHALLENGE) == "one-use-fixture-token"
    assert sum(call[1].endswith("/createTask") for call in client.calls) == 1
    assert clock.sleeps == [3, 9]


def test_polling_stops_at_a_total_deadline(tmp_path, monkeypatch):
    enabled(monkeypatch)
    service, client, clock = solver_for(tmp_path, q_created(), *([{"errorId": 0, "status": "processing"}] * 100))
    with pytest.raises(CheckinError) as error:
        service.solve(site(), CHALLENGE)
    assert error.value.state == "needs_verification"
    assert clock.now <= 120
    assert len(client.calls) <= 41


@pytest.mark.parametrize("token", [None, "", " ", True, 123, "bad\r\ntoken"])
def test_ready_without_a_valid_token_is_a_failure(tmp_path, monkeypatch, token):
    enabled(monkeypatch)
    service, client, _ = solver_for(tmp_path, q_created(), q_ready(token))
    with pytest.raises(CheckinError):
        service.solve(site(), CHALLENGE)
    assert len(client.calls) == 2


def test_single_use_tokens_are_never_cached_between_solves(tmp_path, monkeypatch):
    enabled(monkeypatch)
    service, client, _ = solver_for(tmp_path, q_created(1), q_ready("token-one"), q_created(2), q_ready("token-two"))
    assert service.solve(site(), CHALLENGE) == "token-one"
    assert service.solve(site(), CHALLENGE) == "token-two"
    assert sum(call[1].endswith("/createTask") for call in client.calls) == 2


def test_failed_attempt_still_consumes_durable_budget_after_restart(tmp_path, monkeypatch):
    enabled(monkeypatch)
    monkeypatch.setenv("DAILY_CHECKIN_SOLVER_DAILY_LIMIT", "1")
    service, _, _ = solver_for(tmp_path, httpx.ConnectError("synthetic-provider-secret proxy://user:pass@host"))
    with pytest.raises(CheckinError) as error:
        service.solve(site(), CHALLENGE)
    assert "synthetic-provider-secret" not in str(error.value)
    assert "user:pass" not in str(error.value)
    assert error.value.__suppress_context__
    second, client, _ = solver_for(tmp_path, q_created(), q_ready())
    with pytest.raises(CheckinError) as error:
        second.solve(site(), CHALLENGE)
    assert error.value.state == "rate_limited"
    assert client.calls == []


def test_daily_budget_is_shared_between_both_providers(tmp_path, monkeypatch):
    enabled(monkeypatch)
    enabled(monkeypatch, "pigeon")
    monkeypatch.setenv("DAILY_CHECKIN_SOLVER_DAILY_LIMIT", "1")
    service, _, _ = solver_for(tmp_path, q_created(), q_ready())
    service.solve(site(), CHALLENGE)
    other, client, _ = solver_for(tmp_path)
    with pytest.raises(CheckinError) as error:
        other.solve(site("pigeon"), CHALLENGE)
    assert error.value.state == "rate_limited"
    assert client.calls == []


def test_daily_budget_reservations_are_atomic_across_service_instances(tmp_path, monkeypatch):
    enabled(monkeypatch)
    monkeypatch.setenv("DAILY_CHECKIN_SOLVER_DAILY_LIMIT", "3")

    def attempt(_):
        service, _, _ = solver_for(tmp_path, q_created(), q_ready())
        try:
            return service.solve(site(), CHALLENGE)
        except CheckinError as error:
            return error.state

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(attempt, range(10)))
    assert results.count("one-use-fixture-token") == 3
    assert results.count("rate_limited") == 7


@pytest.mark.parametrize("value", ["0", "-1", "invalid", "99999999999999999999"])
def test_invalid_or_zero_budget_fails_closed(tmp_path, monkeypatch, value):
    enabled(monkeypatch)
    monkeypatch.setenv("DAILY_CHECKIN_SOLVER_DAILY_LIMIT", value)
    service, client, _ = solver_for(tmp_path)
    with pytest.raises(CheckinError) as error:
        service.solve(site(), CHALLENGE)
    assert error.value.state == "rate_limited"
    assert client.calls == []


def test_budget_database_contains_only_counters_not_credentials(tmp_path, monkeypatch):
    enabled(monkeypatch)
    service, _, _ = solver_for(tmp_path, q_created(), q_ready())
    service.solve(site(), CHALLENGE)
    path = budget_path(tmp_path)
    with sqlite3.connect(path) as db:
        dump = "\n".join(db.iterdump())
    assert "synthetic-provider-secret" not in dump
    assert "fixture-token" not in dump
    assert "site.example.test" not in dump
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600


def test_solver_redirects_are_not_followed_or_treated_as_success(tmp_path, monkeypatch):
    enabled(monkeypatch)
    service, client, _ = solver_for(tmp_path, httpx.Response(302, headers={"Location": "https://evil.test/?key=x"}))
    with pytest.raises(CheckinError):
        service.solve(site(), CHALLENGE)
    assert len(client.calls) == 1
    assert client.calls[0][2]["follow_redirects"] is False


def test_solver_does_not_offer_implicit_clearance_or_proxy_fields(tmp_path, monkeypatch):
    enabled(monkeypatch)
    service, client, _ = solver_for(tmp_path, q_created(), q_ready())
    service.solve(site(), CHALLENGE)
    serialized = json.dumps(client.calls[0][2])
    assert "cf_clearance" not in serialized
    assert '"proxy"' not in serialized
    assert '"cookies"' not in serialized
    assert urlsplit(client.calls[0][1]).hostname == "solver.000.moe"


def test_structured_provider_busy_response_preserves_retry_after(tmp_path, monkeypatch):
    enabled(monkeypatch, "pigeon")
    service, client, clock = solver_for(tmp_path, {"errorId": 0, "taskId": "task-fixture"},
                                         httpx.Response(429, headers={"Retry-After": "9"}, json={
                                             "errorId": 1, "errorCode": "ERROR_RATE_LIMIT",
                                         }),
                                         {"errorId": 0, "status": "ready", "solution": {"token": "fixture"}})
    assert service.solve(site("pigeon"), CHALLENGE) == "fixture"
    assert len(client.calls) == 3
    assert clock.sleeps == [1, 9]


@pytest.mark.parametrize("body", [
    {"errorId": 0, "status": {"sensitive": "fixture-secret"}},
    {"errorId": 0, "status": ["ready"]},
    {"errorId": False, "status": "ready", "solution": {"token": "must-not-escape"}},
    {"errorId": 1, "status": "ready", "solution": {"token": "must-not-escape"}},
])
def test_malformed_poll_result_raises_only_safe_checkin_error(tmp_path, monkeypatch, body):
    enabled(monkeypatch)
    service, _, _ = solver_for(tmp_path, q_created(), body)
    with pytest.raises(CheckinError) as error:
        service.solve(site(), CHALLENGE)
    assert "fixture-secret" not in str(error.value)
    assert "must-not-escape" not in str(error.value)


def test_http_429_daily_limit_is_fatal_not_busy_retry(tmp_path, monkeypatch):
    enabled(monkeypatch, "pigeon")
    service, client, _ = solver_for(tmp_path, httpx.Response(429, json={
        "errorId": 1, "errorCode": "ERROR_DAILY_LIMIT",
    }))
    with pytest.raises(CheckinError) as error:
        service.solve(site("pigeon"), CHALLENGE)
    assert error.value.state == "rate_limited"
    assert len(client.calls) == 1


def test_daily_budget_resets_only_when_utc_day_changes(tmp_path, monkeypatch):
    from daily_checkin import solvers

    enabled(monkeypatch)
    monkeypatch.setenv("DAILY_CHECKIN_SOLVER_DAILY_LIMIT", "1")
    monkeypatch.setattr(solvers, "_budget_day", lambda: "2026-10-30")
    service, _, _ = solver_for(tmp_path, q_created(), q_ready())
    service.solve(site(), CHALLENGE)
    monkeypatch.setattr(solvers, "_budget_day", lambda: "2026-10-31")
    second, _, _ = solver_for(tmp_path, q_created(), q_ready())
    assert second.solve(site(), CHALLENGE) == "one-use-fixture-token"
    with sqlite3.connect(budget_path(tmp_path)) as db:
        assert db.execute("SELECT day, used FROM solver_budget ORDER BY day").fetchall() == [
            ("2026-10-30", 1), ("2026-10-31", 1),
        ]


def _process_solve(data_dir, queue):
    try:
        service, _, _ = solver_for(data_dir, q_created(), q_ready())
        queue.put(service.solve(site(), CHALLENGE))
    except CheckinError as error:
        if error.state == "rate_limited":
            queue.put(error.state)
        else:
            queue.put({"state": error.state, "error_class": type(error).__name__,
                       "cause_class": type(error.__context__).__name__})
    except Exception as error:
        queue.put({"state": "unexpected_test_error", "error_class": type(error).__name__})


@pytest.mark.parametrize("repetition", range(8))
def test_daily_budget_is_atomic_across_processes(tmp_path, monkeypatch, repetition):
    enabled(monkeypatch)
    monkeypatch.setenv("DAILY_CHECKIN_SOLVER_DAILY_LIMIT", "2")
    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    processes = [context.Process(target=_process_solve, args=(tmp_path, queue)) for _ in range(4)]
    try:
        for process in processes:
            process.start()
        results = [queue.get(timeout=30) for _ in processes]
        for process in processes:
            process.join(timeout=10)
            assert process.exitcode == 0
        assert results.count("one-use-fixture-token") == 2, results
        assert results.count("rate_limited") == 2, results
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        queue.close()


def test_corrupted_budget_fails_closed_before_network(tmp_path, monkeypatch):
    enabled(monkeypatch)
    budget_path(tmp_path).parent.mkdir()
    budget_path(tmp_path).write_bytes(b"not a sqlite database")
    service, client, _ = solver_for(tmp_path)
    with pytest.raises(CheckinError) as error:
        service.solve(site(), CHALLENGE)
    assert error.value.state == "needs_verification"
    assert client.calls == []


def test_budget_privacy_is_initialized_only_for_its_own_subdirectory(tmp_path, monkeypatch):
    from daily_checkin import solvers

    enabled(monkeypatch)
    calls = []
    ensure = solvers.ensure_private_directory

    def track(path):
        calls.append(path)
        ensure(path)

    monkeypatch.setattr(solvers, "ensure_private_directory", track)
    service, _, _ = solver_for(tmp_path, q_created(), q_ready())
    assert calls == [tmp_path / "solver-budget"]
    assert service.solve(site(), CHALLENGE) == "one-use-fixture-token"
    assert calls == [tmp_path / "solver-budget"]


def test_mocktransport_exercises_the_actual_httpx_request_interface(tmp_path, monkeypatch):
    from daily_checkin.solvers import SolverService

    enabled(monkeypatch, "pigeon")
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/turnstile":
            return httpx.Response(200, json={"errorId": 0, "taskId": "fixture-id"})
        return httpx.Response(200, json={"errorId": 0, "status": "ready", "solution": {"token": "fixture"}})

    clock = Clock()
    with httpx.Client(transport=httpx.MockTransport(handler), trust_env=False) as client:
        service = SolverService(tmp_path, client=client, clock=clock, sleep=clock.sleep)
        assert service.solve(site("pigeon"), CHALLENGE) == "fixture"
    assert len(requests) == 2
    assert requests[1].url.query == b"id=fixture-id"
    assert requests[0].headers["Authorization"] == "Bearer synthetic-provider-secret"
    assert requests[1].headers["Authorization"] == "Bearer synthetic-provider-secret"


def test_solver_retry_after_http_date_is_respected(tmp_path, monkeypatch):
    from daily_checkin import solvers

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat("2026-10-30T00:00:00+00:00").astimezone(tz)

    monkeypatch.setattr(solvers, "datetime", FixedDatetime)
    enabled(monkeypatch)
    service, _, clock = solver_for(tmp_path, q_created(), httpx.Response(429, headers={
        "Retry-After": "Fri, 30 Oct 2026 00:00:09 GMT",
    }), q_ready())
    assert service.solve(site(), CHALLENGE) == "one-use-fixture-token"
    assert clock.sleeps == [3, 9]


def test_unexpected_http_client_response_is_also_a_safe_error(tmp_path, monkeypatch):
    from daily_checkin.solvers import SolverService

    enabled(monkeypatch)

    class InvalidClient:
        def request(self, *args, **kwargs):
            return None

    clock = Clock()
    service = SolverService(tmp_path, client=InvalidClient(), clock=clock, sleep=clock.sleep)
    with pytest.raises(CheckinError):
        service.solve(site(), CHALLENGE)


@pytest.mark.skipif(os.name != "nt", reason="Exercises the actual Windows file-protection race")
def test_budget_initialization_never_scans_a_concurrent_sqlite_journal(tmp_path, monkeypatch):
    import ctypes

    from daily_checkin import solvers, storage
    from daily_checkin.locking import BusyError, ProcessLock

    service, _, _ = solver_for(tmp_path)
    writing, release_writer, committed, constructor_started = (Event() for _ in range(4))
    diagnostics = []
    original_connect = sqlite3.connect
    original_protect = storage._protect_windows_path

    class PausedConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            result = super().execute(sql, *args, **kwargs)
            if sql.startswith("INSERT INTO solver_budget"):
                writing.set()
                assert release_writer.wait(5), "Synthetic writer was not released"
            return result

        def commit(self):
            super().commit()
            committed.set()

    def connect(*args, **kwargs):
        return original_connect(*args, **kwargs, factory=PausedConnection)

    def protect(path, *, directory):
        is_journal = path.name == "budget.sqlite3-journal"
        if is_journal:
            # Freeze the real enumeration/CreateFileW gap, then let SQLite
            # remove its real rollback journal before the protection call.
            release_writer.set()
            assert committed.wait(5), "Synthetic journal was not committed"
        try:
            original_protect(path, directory=directory)
        except Exception as error:
            diagnostics.append({"error_class": type(error).__name__,
                                "winerror": ctypes.get_last_error(), "is_journal": is_journal})
            raise

    def initialize():
        constructor_started.set()
        return solvers.SolverService(tmp_path, client=Client())

    monkeypatch.setattr(solvers.sqlite3, "connect", connect)
    monkeypatch.setattr(storage, "_protect_windows_path", protect)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(service._reserve)
        try:
            assert writing.wait(5), "Synthetic writer never reached its transaction"
            constructor = pool.submit(initialize)
            assert constructor_started.wait(5)
            # With the fix the writer owns this gate, so initialization cannot
            # enumerate yet. Without it the protection hook forces the race.
            try:
                with ProcessLock(tmp_path / "solver-budget.lock"):
                    pass
            except BusyError:
                release_writer.set()
            try:
                constructor.result(timeout=5)
            except CheckinError:
                pytest.fail(f"Budget constructor raced with its writer: {diagnostics}", pytrace=False)
        finally:
            release_writer.set()
            writer.result(timeout=5)
    assert diagnostics == []


def test_budget_privacy_and_transaction_hold_the_same_process_gate(tmp_path, monkeypatch):
    from daily_checkin import solvers
    from daily_checkin.locking import BusyError, ProcessLock

    enabled(monkeypatch)
    protected_sections = []
    original_ensure = solvers.ensure_private_directory
    original_connect = sqlite3.connect

    def check_gate(section):
        try:
            with ProcessLock(tmp_path / "solver-budget.lock"):
                pytest.fail(f"Budget {section} is not serialized against privacy initialization")
        except BusyError:
            protected_sections.append(section)

    def ensure(path):
        check_gate("permissions")
        original_ensure(path)

    class CheckedConnection(sqlite3.Connection):
        def execute(self, *args, **kwargs):
            check_gate("statement")
            return super().execute(*args, **kwargs)

        def commit(self):
            check_gate("commit")
            return super().commit()

        def close(self):
            check_gate("close")
            return super().close()

    def connect(*args, **kwargs):
        check_gate("connect")
        return original_connect(*args, **kwargs, factory=CheckedConnection)

    monkeypatch.setattr(solvers, "ensure_private_directory", ensure)
    monkeypatch.setattr(solvers.sqlite3, "connect", connect)
    service, _, _ = solver_for(tmp_path, q_created(), q_ready())
    assert service.solve(site(), CHALLENGE) == "one-use-fixture-token"
    assert {"permissions", "statement", "commit", "close", "connect"} <= set(protected_sections)


@pytest.mark.parametrize("phase", ["constructor", "reservation"])
def test_budget_process_gate_has_a_bounded_wait(tmp_path, monkeypatch, phase):
    from daily_checkin import solvers
    from daily_checkin.locking import ProcessLock

    service, client, _ = solver_for(tmp_path)
    lock_clock = Clock()
    monkeypatch.setattr(solvers, "time", SimpleNamespace(monotonic=lock_clock, sleep=lock_clock.sleep))
    with ProcessLock(tmp_path / "solver-budget.lock"):
        with pytest.raises(CheckinError) as error:
            if phase == "constructor":
                solver_for(tmp_path)
            else:
                service._reserve()
    assert error.value.state == "needs_verification"
    assert lock_clock.now == pytest.approx(10)
    assert client.calls == []
    assert not budget_path(tmp_path).exists()


def test_budget_process_gate_is_released_before_provider_http(tmp_path, monkeypatch):
    from daily_checkin.solvers import SolverService
    from daily_checkin.locking import ProcessLock

    enabled(monkeypatch)

    class UnlockedClient(Client):
        def request(self, *args, **kwargs):
            with ProcessLock(tmp_path / "solver-budget.lock"):
                return super().request(*args, **kwargs)

    client = UnlockedClient(q_created(), q_ready())
    clock = Clock()
    service = SolverService(tmp_path, client=client, clock=clock, sleep=clock.sleep)
    assert service.solve(site(), CHALLENGE) == "one-use-fixture-token"
    assert len(client.calls) == 2


def test_budget_process_gate_is_released_after_initialization_failure(tmp_path, monkeypatch):
    from daily_checkin import solvers
    from daily_checkin.locking import ProcessLock

    def denied(_):
        raise PermissionError("synthetic-private-path")

    monkeypatch.setattr(solvers, "ensure_private_directory", denied)
    with pytest.raises(CheckinError):
        solver_for(tmp_path)
    with ProcessLock(tmp_path / "solver-budget.lock"):
        pass
