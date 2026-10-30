"""Offline dashboard QA fixture. Never creates a browser or contacts any site."""

import argparse
import time
from datetime import datetime, timezone
from pathlib import Path

import uvicorn

from daily_checkin.config import site_day
from daily_checkin.models import Identity, Observation, RunResult, SiteConfig
from daily_checkin.storage import Store
from daily_checkin.web import create_app


class FixtureRunner:
    def __init__(self, store):
        self.store = store

    def run(self, site_ids=None, *, execute=False, on_result=None):
        results = []
        for site in self.store.list_sites():
            if site_ids is not None and site.id not in site_ids:
                continue
            day = site_day(site)
            existing = self.store.receipt(site.id, site.expected_uid or "7", day)
            if not site.enabled:
                state = "skipped"
            elif not site.expected_uid:
                state = "needs_login"
            elif existing and existing["state"] == "uncertain":
                state = "uncertain"
            elif existing and existing["state"] in {"success", "already"}:
                state = "already"
            else:
                state = "success" if execute else "ready"
            observation = Observation(state, "Offline UI fixture only.", day=day,
                                      reward=3 if state == "success" else None)
            if site.expected_uid:
                self.store.record_result(site.id, site.expected_uid, day, observation, time.time())
            result = RunResult(site.id, state, observation.message, day, observation.reward)
            results.append(result)
            if on_result is not None:
                on_result(result)
            time.sleep(0.4)  # Simulated work exposes in-progress rendering, with no network.
        return results

    def login(self, site_id, *, timeout=300):
        self.store.bind_identity(site_id, "7")
        return Identity("7")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8877)
    args = parser.parse_args()
    store = Store(args.data_dir)
    if not store.list_sites():
        store.upsert_sites([
            SiteConfig("demo-ready", "\u6668\u5149 API", "https://morning.example.com", expected_uid="7"),
            SiteConfig("demo-done", "\u6797\u95f4\u516c\u76ca", "https://forest.example.com", expected_uid="7",
                       timezone_verified=True),
            SiteConfig("demo-pending", "\u6e05\u98ce\u5de5\u4f5c\u7ad9", "https://wind.example.com", expected_uid="7"),
            SiteConfig("demo-login", "GitHub \u767b\u5f55\u793a\u4f8b", "https://github-demo.example.com",
                       login_method="github"),
            SiteConfig("demo-off", "\u5df2\u6682\u505c\u7684\u7ad9\u70b9", "https://paused.example.com",
                       expected_uid="7", enabled=False),
        ])
        now = datetime.now(timezone.utc).timestamp()
        for identifier, state in (("demo-done", "already"), ("demo-pending", "uncertain")):
            site = store.get_site(identifier)
            store.record_result(site.id, "7", site_day(site), Observation(state, "Offline UI fixture only."), now)
    uvicorn.run(create_app(args.data_dir, runner=FixtureRunner(store)), host="127.0.0.1",
                port=args.port, access_log=False)


if __name__ == "__main__":
    main()
