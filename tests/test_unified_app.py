import pytest
from fastapi.testclient import TestClient

from daily_checkin.reader.web import create_app as create_reader_app
from daily_checkin.web import create_app


class FakeCoordinator:
    def __init__(self):
        self.closed = False
        self.commands = []
        self.store = self

    def status(self):
        return {"browser_open": False, "run": None, "events": []}

    def export_events(self):
        return []

    async def command(self, action, payload=None):
        self.commands.append((action, payload))
        return self.status()

    async def shutdown(self):
        self.closed = True


@pytest.fixture
def coordinator():
    return FakeCoordinator()


@pytest.fixture
def client(tmp_path, coordinator):
    reader = create_reader_app(coordinator, port=8769)
    app = create_app(tmp_path, reader_app=reader, reader_shutdown=coordinator.shutdown)
    with TestClient(app, base_url="http://127.0.0.1:8769") as value:
        yield value


def test_reader_page_and_assets_are_mounted(client):
    assert client.get("/reader", follow_redirects=False).status_code == 307
    page = client.get("/reader/")
    assert page.status_code == 200
    assert "LinuxDo Reader" in page.text
    assert "static/app.js" in page.text
    assert client.get("/reader/static/app.js").status_code == 200
    assert client.get("/reader/static/styles.css").status_code == 200


def test_reader_api_does_not_need_the_checkin_token(client):
    assert client.get("/reader/api/status").status_code == 200
    assert client.get("/reader/api/bootstrap").json()["token"]


def test_reader_control_still_requires_its_own_token(client, coordinator):
    response = client.post(
        "/reader/api/control",
        json={"action": "stop"},
        headers={"Origin": "http://127.0.0.1:8769", "X-Reader-Token": "wrong"},
    )
    assert response.status_code == 403
    assert coordinator.commands == []


def test_checkin_write_still_requires_its_session_token(client):
    assert client.post("/api/run", json={"execute": False}).status_code == 403


def test_loopback_alias_reaches_the_reader(tmp_path, coordinator):
    reader = create_reader_app(coordinator, port=8769)
    app = create_app(tmp_path, reader_app=reader)
    with TestClient(app, base_url="http://localhost:8769") as value:
        assert value.get("/reader/api/status").status_code == 200


def test_missing_reader_shows_a_fallback_page(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8769") as value:
        assert value.get("/reader", follow_redirects=False).status_code == 307
        assert value.get("/reader/").status_code == 503


def test_reader_shutdown_runs_with_the_parent_lifespan(tmp_path, coordinator):
    reader = create_reader_app(coordinator, port=8769)
    app = create_app(tmp_path, reader_app=reader, reader_shutdown=coordinator.shutdown)
    with TestClient(app, base_url="http://127.0.0.1:8769"):
        pass
    assert coordinator.closed is True
