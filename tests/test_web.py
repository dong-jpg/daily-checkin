import threading

import pytest
from fastapi.testclient import TestClient

from daily_checkin.models import Identity, RunResult, SiteConfig
from daily_checkin.storage import Store
from daily_checkin.web import create_app


class FakeRunner:
    def __init__(self):
        self.calls = []
        self.gate = threading.Event()
        self.gate.set()

    def run(self, site_ids=None, *, execute=False):
        self.calls.append((site_ids, execute))
        self.gate.wait(timeout=5)
        return [RunResult("test", "ready")]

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


def test_unknown_site_rejected_before_job_creation(setup):
    client, runner, headers = setup
    assert client.post("/api/run", json={"site_ids": ["missing"], "execute": True}, headers=headers).status_code == 404
    assert runner.calls == []


def test_solver_status_contains_presence_not_keys(setup, monkeypatch):
    client, _, _ = setup
    monkeypatch.setenv("DAILY_CHECKIN_SOLVERQ_KEY", "NEVER-SHOW-THIS-KEY")
    result = client.get("/api/session")
    assert "NEVER-SHOW-THIS-KEY" not in result.text


def test_payload_type_cannot_coerce_string_to_execute(setup):
    client, runner, headers = setup
    assert client.post("/api/run", json={"execute": "false"}, headers=headers).status_code == 422
    assert runner.calls == []
