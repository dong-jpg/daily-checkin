import threading
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from daily_checkin.models import Identity, Observation, RunResult, SiteConfig
from daily_checkin.locking import ProcessLock
from daily_checkin.runner import Runner
from daily_checkin.storage import Store
from daily_checkin.web import create_app


class FakeRunner:
    def __init__(self):
        self.calls = []
        self.gate = threading.Event()
        self.gate.set()

    def run(self, site_ids=None, *, execute=False, on_result=None):
        self.calls.append((site_ids, execute))
        self.gate.wait(timeout=5)
        result = RunResult("test", "ready")
        if on_result is not None:
            on_result(result)
        return [result]

    def login(self, site_id, *, timeout=300):
        self.calls.append(("login", site_id))
        return Identity("7")


@pytest.fixture
def setup(tmp_path):
    store = Store(tmp_path)
    store.upsert_sites([SiteConfig("test", "Test <script>", "https://example.com", expected_uid="7")])
    runner = FakeRunner()
    with TestClient(create_app(tmp_path, runner=runner), base_url="http://127.0.0.1:8769") as client:
        token = client.get("/api/session").json()["csrf_token"]
        yield client, runner, {"X-Checkin-Token": token, "Origin": "http://127.0.0.1:8769"}


def test_read_only_endpoints_never_start_work(setup):
    client, runner, _ = setup
    assert client.get("/health").json() == {"status": "ok"}
    sites = client.get("/api/sites").json()["sites"]
    assert sites[0]["bound"] is True
    assert "expected_uid" not in sites[0]
    assert not client.get("/api/job").json()["running"]
    assert runner.calls == []


def test_mutation_requires_csrf(setup):
    client, runner, _ = setup
    assert client.post("/api/run", json={"execute": True}).status_code == 403
    assert runner.calls == []


def test_cross_origin_and_cross_site_requests_rejected(setup):
    client, runner, headers = setup
    assert client.post("/api/run", json={"execute": True},
                       headers={**headers, "Origin": "https://evil.test"}).status_code == 403
    assert client.post("/api/run", json={},
                       headers={**headers, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert runner.calls == []


def test_dns_rebinding_host_rejected(setup):
    client, _, _ = setup
    assert client.get("/api/session", headers={"Host": "attacker.example"}).status_code == 400


def test_run_defaults_to_status_only(setup):
    client, runner, headers = setup
    response = client.post("/api/run", json={"site_ids": ["test"]}, headers=headers)
    assert response.status_code == 202
    for _ in range(50):
        if not client.get("/api/job").json()["running"]:
            break
    assert runner.calls == [(["test"], False)]


def test_busy_job_cannot_overlap(setup):
    client, runner, headers = setup
    runner.gate.clear()
    try:
        assert client.post("/api/run", json={}, headers=headers).status_code == 202
        assert client.post("/api/sites/test/login", json={}, headers=headers).status_code == 409
    finally:
        runner.gate.set()


def test_configuration_is_allowlisted(setup):
    client, _, headers = setup
    assert client.patch("/api/sites/test", json={"enabled": False}, headers=headers).status_code == 200
    assert client.patch("/api/sites/test", json={"origin": "https://evil.test"}, headers=headers).status_code == 422
    assert client.patch("/api/sites/test", json={"expected_uid": "9"}, headers=headers).status_code == 422


def test_lottery_preference_is_allowlisted_and_visible(setup):
    client, _, headers = setup
    assert client.patch("/api/sites/test", json={"lottery": "free"}, headers=headers).status_code == 200
    assert client.get("/api/sites").json()["sites"][0]["lottery"] == "free"
    assert client.patch("/api/sites/test", json={"lottery": "jackpot"}, headers=headers).status_code == 422


def test_sites_listing_carries_the_day_s_lottery_report(setup, tmp_path):
    client, _, _ = setup
    store = Store(tmp_path)
    store.record_lottery("test", "7", "2026-10-30",
                         {"day": "2026-10-30", "draws": 2, "stopped": "done"}, 1000)
    site = client.get("/api/sites").json()["sites"][0]
    assert site["lottery"] == "off"
    assert site["lottery_report"]["draws"] == 2


def test_unknown_site_rejected_before_job_creation(setup):
    client, runner, headers = setup
    assert client.post("/api/run", json={"site_ids": ["missing"], "execute": True}, headers=headers).status_code == 404
    assert runner.calls == []


def test_delete_site_requires_csrf(setup):
    client, runner, _ = setup
    assert client.delete("/api/sites/test").status_code == 403
    assert runner.calls == []
    assert [site["id"] for site in client.get("/api/sites").json()["sites"]] == ["test"]


def test_delete_site_removes_it_from_listings(setup):
    client, _, headers = setup
    assert client.delete("/api/sites/test", headers=headers).status_code == 200
    assert client.delete("/api/sites/test", headers=headers).status_code == 404
    assert client.get("/api/sites").json()["sites"] == []
    assert client.patch("/api/sites/test", json={"enabled": False}, headers=headers).status_code == 404


def test_delete_site_blocked_while_job_is_running(setup):
    client, runner, headers = setup
    runner.gate.clear()
    try:
        assert client.post("/api/run", json={}, headers=headers).status_code == 202
        assert client.delete("/api/sites/test", headers=headers).status_code == 409
    finally:
        runner.gate.set()
    assert [site["id"] for site in client.get("/api/sites").json()["sites"]] == ["test"]


def test_delete_site_blocked_while_external_process_holds_lock(setup, tmp_path):
    client, _, headers = setup
    with ProcessLock(tmp_path / "execution.lock"):
        assert client.delete("/api/sites/test", headers=headers).status_code == 409
    assert [site["id"] for site in client.get("/api/sites").json()["sites"]] == ["test"]
    assert client.delete("/api/sites/test", headers=headers).status_code == 200


@pytest.fixture
def relay_app(tmp_path):
    from daily_checkin.relay import LoginRelay

    store = Store(tmp_path)
    store.upsert_sites([SiteConfig("test", "Test", "https://example.com", expected_uid="7")])
    relay = LoginRelay(launcher=lambda browser, url: None, clock=lambda: 1000.0, sleep=lambda s: None)
    from daily_checkin.web import create_app
    app = create_app(tmp_path, runner=FakeRunner(), relay=relay)
    with TestClient(app, base_url="http://127.0.0.1:8769") as client:
        yield client, relay


def test_helper_page_is_served_locally_without_csrf(relay_app):
    client, _ = relay_app
    response = client.get("/browser-login.html")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_relay_endpoints_exempt_from_csrf_but_require_ticket(relay_app):
    client, relay = relay_app
    ticket = relay.begin("https://github.com/login/oauth/authorize?client_id=x&state=abc",
                         site_id="test", site_origin="https://example.com", site_login_path="/login")
    headers = {"X-Browser-Relay-Ticket": ticket}
    # No CSRF token: relay paths must still answer with a valid ticket.
    state = client.get("/api/browser-relay/state", headers=headers)
    assert state.status_code == 200
    assert state.json()["status"] == "waiting_helper"
    # A missing or bogus ticket is rejected.
    assert client.get("/api/browser-relay/state").status_code == 401
    assert client.get("/api/browser-relay/state",
                      headers={"X-Browser-Relay-Ticket": "not-a-real-ticket-value!!"}).status_code in (400, 401)
    # Claim works without CSRF but binds the client nonce.
    claim = client.post("/api/browser-relay/claim", headers=headers,
                        json={"client": "a" * 43, "helper_version": "1.0.0"})
    assert claim.status_code == 200
    assert claim.json()["authorization_url"].startswith("https://github.com/")
    # Callback with the wrong client is rejected.
    callback = "https://example.com/oauth/github?code=1&state=abc"
    assert client.post("/api/browser-relay/callback", headers=headers,
                       json={"client": "b" * 43, "callback": callback}).status_code == 400
    assert client.post("/api/browser-relay/callback", headers=headers,
                       json={"client": "a" * 43, "callback": callback}).status_code == 200
    assert relay.wait(ticket, 0.05) == callback


def test_relay_preflight_allows_extension_origin(relay_app):
    client, _ = relay_app
    preflight = client.options("/api/browser-relay/claim", headers={
        "Origin": "chrome-extension://abcdefghijklmnopabcdefghijklmnop",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type, x-browser-relay-ticket",
    })
    assert preflight.status_code in (200, 204)
    assert preflight.headers.get("access-control-allow-origin") == "chrome-extension://abcdefghijklmnopabcdefghijklmnop"
    assert preflight.headers.get("access-control-allow-private-network") == "true"


def test_relay_rejects_disallowed_origins(relay_app):
    client, _ = relay_app
    response = client.get("/api/browser-relay/state", headers={"Origin": "https://evil.test"})
    assert response.status_code == 403


def test_relay_body_is_limited_and_json(relay_app):
    client, relay = relay_app
    ticket = relay.begin("https://github.com/login/oauth/authorize?client_id=x&state=abc",
                         site_id="test", site_origin="https://example.com", site_login_path="/login")
    headers = {"X-Browser-Relay-Ticket": ticket, "Content-Type": "application/json"}
    response = client.post("/api/browser-relay/claim", headers=headers, content=b"x" * 40000)
    assert response.status_code == 400


def test_solver_status_contains_presence_not_keys(setup, monkeypatch):
    client, _, _ = setup
    monkeypatch.setenv("DAILY_CHECKIN_SOLVERQ_KEY", "NEVER-SHOW-THIS-KEY")
    result = client.get("/api/session")
    assert "NEVER-SHOW-THIS-KEY" not in result.text


def test_payload_type_cannot_coerce_string_to_execute(setup):
    client, runner, headers = setup
    assert client.post("/api/run", json={"execute": "false"}, headers=headers).status_code == 422
    assert runner.calls == []


def test_worker_publishes_first_site_while_second_is_blocked_and_gets_do_no_work(tmp_path):
    store = Store(tmp_path)
    store.upsert_sites([SiteConfig(identifier, identifier.title(), f"https://{identifier}.example", expected_uid="7")
                        for identifier in ("first", "second")])
    blocked, release = threading.Event(), threading.Event()
    calls, worker_threads = [], []

    class Transport:
        def __init__(self, site):
            self.site = site

        def identity(self):
            calls.append((self.site.id, "identity"))
            return Identity("7")

        def status(self, day):
            calls.append((self.site.id, "status"))
            if self.site.id == "second":
                worker_threads.append(threading.current_thread())
                blocked.set()
                assert release.wait(10), "Test must release the second site"
            return Observation("due", day=day)

        def detect_challenge(self):
            return None

        def submit(self, day, *, token=None):
            calls.append((self.site.id, "submit"))
            return Observation("success", day=day, reward=5)

    class Factory:
        @contextmanager
        def open(self, site):
            calls.append((site.id, "open"))
            yield Transport(site)

    runner = Runner(store, Factory(), clock=lambda: datetime(2026, 10, 30, 2, tzinfo=timezone.utc),
                    adapter_factory=lambda s, t: t)
    with TestClient(create_app(tmp_path, runner=runner), base_url="http://127.0.0.1:8769") as client:
        token = client.get("/api/session").json()["csrf_token"]
        try:
            assert client.post("/api/run", json={"execute": True},
                               headers={"X-Checkin-Token": token}).status_code == 202
            assert blocked.wait(10), "Worker must reach the second site"
            snapshot = client.get("/api/job").json()
            assert snapshot["running"] is True
            assert [(result["site_id"], result["state"]) for result in snapshot["results"]] == [("first", "success")]
            assert snapshot["results"][0]["reward"] == 5
            before_reads = list(calls)
            for _ in range(3):
                sites = client.get("/api/sites").json()["sites"]
                assert sites[0]["last_result"]["state"] == "success"
                assert client.get("/api/job").json()["running"] is True
            assert calls == before_reads
        finally:
            release.set()
            for thread in worker_threads:
                thread.join(timeout=10)
                assert not thread.is_alive()
        finished = client.get("/api/job").json()
        assert finished["running"] is False
        assert [(result["site_id"], result["state"]) for result in finished["results"]] == [
            ("first", "success"), ("second", "success")]
