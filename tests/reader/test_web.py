import asyncio
import re

import pytest
from fastapi.testclient import TestClient

from daily_checkin.reader.web import create_app


class LocalCoordinator:
    def __init__(self):
        self.commands = []
        self.closed = False
        self.failure = None
        self.store = self

    def export_events(self):
        return [{"kind": "uncertain"}]

    def status(self):
        return {"browser_open": False, "run": None, "events": [{"kind": "uncertain"}]}

    async def command(self, action, payload=None):
        self.commands.append((action, payload))
        if self.failure:
            raise self.failure
        return self.status()

    async def shutdown(self):
        self.closed = True


@pytest.fixture
def coordinator():
    return LocalCoordinator()


@pytest.fixture
def client(coordinator):
    with TestClient(create_app(coordinator), base_url="http://127.0.0.1:8771") as value:
        yield value


def auth_headers(client):
    response = client.get("/api/bootstrap")
    assert response.status_code == 200
    return {
        "Origin": "http://127.0.0.1:8771",
        "X-Reader-Token": response.json()["token"],
    }


def test_status_is_local_only(client, coordinator):
    assert client.get("/api/status").json()["browser_open"] is False
    assert client.get("/api/bootstrap").status_code == 200
    assert coordinator.commands == []
    assert client.post("/api/control", json={"action": "login"}).status_code == 403
    assert coordinator.commands == []


def test_authenticated_control_is_explicit(client, coordinator):
    response = client.post(
        "/api/control", json={"action": "diagnose", "payload": {}}, headers=auth_headers(client)
    )
    assert response.status_code == 200
    assert coordinator.commands == [("diagnose", {})]


@pytest.mark.parametrize("origin", ["https://evil.example", "null"])
def test_foreign_origin_cannot_read_token_or_control(client, coordinator, origin):
    headers = auth_headers(client) | {"Origin": origin}
    assert client.get("/api/bootstrap", headers={"Origin": origin}).status_code == 403
    assert client.post("/api/control", json={"action": "login"}, headers=headers).status_code == 403
    assert coordinator.commands == []


@pytest.mark.parametrize(
    "host", ["evil.example", "127.0.0.1:1234", "127.0.0.1.evil:8771"]
)
def test_exact_host_is_required(client, host):
    assert client.get("/api/bootstrap", headers={"Host": host}).status_code == 400


def test_cross_site_fetch_metadata_is_denied(client, coordinator):
    headers = auth_headers(client) | {"Sec-Fetch-Site": "cross-site"}
    assert client.post("/api/control", json={"action": "login"}, headers=headers).status_code == 403
    assert client.get("/api/bootstrap", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert coordinator.commands == []


def test_token_is_process_scoped_and_no_cache(client):
    first = client.get("/api/bootstrap")
    assert len(first.json()["token"]) >= 32
    assert first.headers["cache-control"] == "no-store"
    with TestClient(create_app(LocalCoordinator()), base_url="http://127.0.0.1:8771") as other:
        headers = auth_headers(client)
        assert (
            other.post("/api/control", json={"action": "login"}, headers=headers).status_code == 403
        )


def test_missing_origin_or_token_is_denied(client, coordinator):
    headers = auth_headers(client)
    for incomplete in (
        {"Origin": headers["Origin"]},
        {"X-Reader-Token": headers["X-Reader-Token"]},
    ):
        assert (
            client.post("/api/control", json={"action": "login"}, headers=incomplete).status_code
            == 403
        )
    assert coordinator.commands == []


@pytest.mark.parametrize(
    "body",
    [
        {"action": "arbitrary"},
        {"action": "login", "surprise": 1},
        {"action": "login", "payload": []},
    ],
)
def test_invalid_commands_never_reach_coordinator(client, coordinator, body):
    assert client.post("/api/control", json=body, headers=auth_headers(client)).status_code == 422
    assert coordinator.commands == []


def test_body_format_and_size_are_bounded(client, coordinator):
    headers = auth_headers(client)
    assert client.post("/api/control", content="action=login", headers=headers).status_code == 415
    headers["Content-Type"] = "application/json"
    assert client.post("/api/control", content="not-json", headers=headers).status_code == 422
    response = client.post(
        "/api/control", content='{"action":"' + "x" * 17000 + '"}', headers=headers
    )
    assert response.status_code == 413
    assert coordinator.commands == []


def test_internal_errors_are_redacted(client, coordinator):
    coordinator.failure = RuntimeError("COOKIE_PRIVATE_value account@example.invalid")
    response = client.post("/api/control", json={"action": "login"}, headers=auth_headers(client))
    assert response.status_code == 500
    assert "COOKIE_PRIVATE" not in response.text
    assert "account@" not in response.text
    assert response.json()["error"] == "internal_error"


def test_status_and_export_have_security_headers(client):
    response = client.get("/api/export")
    assert response.status_code == 200
    assert response.json() == [{"kind": "uncertain"}]
    assert "attachment" in response.headers["content-disposition"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert "access-control-allow-origin" not in response.headers


def test_all_page_assets_are_served_at_their_actual_urls(client):
    html = client.get("/")
    assert html.status_code == 200
    assets = re.findall(r'(?:href|src)="(static/[^\"]+)"', html.text)
    assert len(assets) == 2
    for path in assets:
        response = client.get("/" + path)
        assert response.status_code == 200, path
        assert len(response.content) > 100
    assert "text/css" in client.get("/static/styles.css").headers["content-type"]
    assert "javascript" in client.get("/static/app.js").headers["content-type"]


def test_remote_binding_rejected(coordinator):
    with pytest.raises(ValueError):
        create_app(coordinator, host="0.0.0.0")


def test_shutdown_runs_on_lifespan_exit():
    coordinator = LocalCoordinator()
    with TestClient(create_app(coordinator), base_url="http://127.0.0.1:8771"):
        assert coordinator.closed is False
    assert coordinator.closed is True


def test_duplicate_and_non_ascii_token_are_denied(client, coordinator):
    token = auth_headers(client)["X-Reader-Token"]
    duplicate = [
        ("Origin", "http://127.0.0.1:8771"),
        ("X-Reader-Token", token),
        ("X-Reader-Token", "wrong"),
    ]
    assert (
        client.post("/api/control", json={"action": "login"}, headers=duplicate).status_code == 403
    )
    headers = {b"Origin": b"http://127.0.0.1:8771", b"X-Reader-Token": b"\xff"}
    assert client.post("/api/control", json={"action": "login"}, headers=headers).status_code == 403
    assert coordinator.commands == []


async def test_unfinished_authenticated_upload_has_receive_deadline(monkeypatch):
    from daily_checkin.reader import web

    monkeypatch.setattr(web, "BODY_TIMEOUT_SECONDS", 0.05, raising=False)
    coordinator = LocalCoordinator()
    app = create_app(coordinator)
    with TestClient(app, base_url="http://127.0.0.1:8771") as client:
        token = client.get("/api/bootstrap").json()["token"]
        first = True
        sent = []

        async def receive():
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": b'{"action":', "more_body": True}
            await asyncio.Event().wait()

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/control",
            "raw_path": b"/api/control",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"127.0.0.1:8771"),
                (b"origin", b"http://127.0.0.1:8771"),
                (b"content-type", b"application/json"),
                (b"x-reader-token", token.encode()),
            ],
            "server": ("127.0.0.1", 8771),
            "client": ("127.0.0.1", 23456),
        }
        await asyncio.wait_for(app(scope, receive, send), timeout=0.5)
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 408
    assert coordinator.commands == []


def test_loopback_alias_is_accepted(client):
    assert client.get("/api/bootstrap", headers={"Host": "localhost:8771"}).status_code == 200
