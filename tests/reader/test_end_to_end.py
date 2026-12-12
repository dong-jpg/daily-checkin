from fastapi.testclient import TestClient

from daily_checkin.reader.coordinator import Coordinator
from daily_checkin.reader.models import Evidence
from daily_checkin.reader.storage import Store
from daily_checkin.reader.web import create_app

from .fakes import FakeBrowser, FakeClock, eventually


def test_offline_api_diagnostic_reading_restriction_and_restart(tmp_path):
    clock = FakeClock()
    database = tmp_path / "reader.sqlite3"
    store = Store(database)
    browser = FakeBrowser(clock)
    coordinator = Coordinator(store, browser, clock=clock.time, monotonic=clock.monotonic)
    with TestClient(create_app(coordinator), base_url="http://127.0.0.1:8771") as client:
        assert client.get("/api/status").json()["adapter_validated"] is False
        assert browser.calls == []
        token = client.get("/api/bootstrap").json()["token"]
        headers = {"Origin": "http://127.0.0.1:8771", "X-Reader-Token": token}

        def control(action, payload=None):
            return client.post(
                "/api/control", json={"action": action, "payload": payload or {}}, headers=headers
            )

        assert control("login").status_code == 200
        assert control("bind").json()["identity"]["user_id"] == 7
        assert control("diagnose").status_code == 200
        client.portal.call(eventually, lambda: coordinator.status()["adapter_validated"])
        client.portal.call(browser.emit, browser.ack((1, 3)))
        assert client.get("/api/status").json()["counts"]["acknowledged"] == 2
        assert control("stop").status_code == 200
        assert "scroll" not in browser.calls
        assert "summary" not in browser.calls

        response = control("start", {"options": {"max_run_seconds": 60, "dwell_seconds": 0.1}})
        assert response.status_code == 200
        client.portal.call(
            browser.emit,
            Evidence(
                "restriction", clock.time(), status=429, reason="rate_limited", wait_seconds=120
            ),
        )
        client.portal.call(eventually, lambda: coordinator.status()["run"]["state"] == "cooldown")
        before = list(browser.calls)
        assert control("start").status_code == 409
        assert control("diagnostic_restart").status_code == 409
        assert browser.calls == before
        export = client.get("/api/export")
        assert export.status_code == 200
        assert "user_id" not in export.text
        assert "username" not in export.text
        assert "reader" not in export.text
        assert "token" not in export.text
        assert any(event["reason"] == "rate_limited" for event in export.json())
    store.close()

    reopened = Store(database)
    second_browser = FakeBrowser(clock)
    second = Coordinator(reopened, second_browser, clock=clock.time, monotonic=clock.monotonic)
    with TestClient(create_app(second), base_url="http://127.0.0.1:8771") as client:
        snapshot = client.get("/api/status").json()
        assert snapshot["restriction"]["reason"] == "rate_limited"
        assert snapshot["browser_open"] is False
        assert second_browser.calls == []
    reopened.close()
