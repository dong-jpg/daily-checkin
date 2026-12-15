import json
from contextlib import contextmanager

from daily_checkin.cli import main
from daily_checkin.models import CheckinError, RunResult


def test_init_and_list_are_offline(tmp_path, capsys):
    assert main(["--data-dir", str(tmp_path), "init"]) == 0
    assert main(["--data-dir", str(tmp_path), "list"]) == 0
    result = capsys.readouterr().out
    assert "anyrouter" in result and "altare" in result


def test_import_backup_reports_counts_not_credentials(tmp_path, capsys):
    source = tmp_path / "input.json"
    source.write_text(json.dumps({"accounts": {"accounts": [{
        "site_url": "https://example.com", "health": {"status": "healthy"}, "disabled": False,
        "account_info": {"id": 7, "access_token": "PRIVATE-TOKEN"},
    }]}}), encoding="utf-8")
    assert main(["--data-dir", str(tmp_path / "data"), "import-backup", str(source)]) == 0
    result = capsys.readouterr().out
    assert "PRIVATE-TOKEN" not in result and "1" in result


def test_run_is_dry_by_default_and_partial_failure_nonzero(tmp_path, capsys, monkeypatch):
    calls = []

    class FakeRunner:
        def __init__(self, *args, **kwargs):
            pass

        def run(self, site_ids=None, *, execute=False):
            calls.append(execute)
            return [RunResult("test", "success"), RunResult("other", "needs_login")]

    monkeypatch.setattr("daily_checkin.cli.Runner", FakeRunner)
    assert main(["--data-dir", str(tmp_path), "run"]) != 0
    assert calls == [False]
    assert "needs_login" in capsys.readouterr().out


def test_invalid_json_does_not_echo_secret_line(tmp_path, capsys):
    source = tmp_path / "input.json"
    source.write_text('{"access_token": "SECRET" broken}', encoding="utf-8")
    assert main(["--data-dir", str(tmp_path / "data"), "import-backup", str(source)]) != 0
    result = capsys.readouterr()
    assert "SECRET" not in result.out + result.err


def test_remove_deletes_local_site_metadata_only(tmp_path, capsys):
    data = str(tmp_path / "data")
    assert main(["--data-dir", data, "init"]) == 0
    assert main(["--data-dir", data, "remove", "sidrune"]) == 0
    result = capsys.readouterr().out
    assert '"removed": "sidrune"' in result
    assert main(["--data-dir", data, "list"]) == 0
    listing = capsys.readouterr().out
    assert "sidrune" not in listing and "code28" in listing


def test_remove_unknown_site_fails_without_inventing_results(tmp_path, capsys):
    assert main(["--data-dir", str(tmp_path / "data"), "init"]) == 0
    assert main(["--data-dir", str(tmp_path / "data"), "remove", "missing"]) == 2
    assert "removed" not in capsys.readouterr().out


def _fake_runner(monkeypatch, results):
    class FakeRunner:
        def __init__(self, *args, **kwargs):
            pass

        def run(self, site_ids=None, *, execute=False):
            return results

    monkeypatch.setattr("daily_checkin.cli.Runner", FakeRunner)


def test_run_renew_wraps_results_and_lets_execute_spend(tmp_path, capsys, monkeypatch):
    _fake_runner(monkeypatch, [RunResult("test", "success")])
    seen = {}

    def fake_plan(client, *, product_types, execute):
        seen["product_types"], seen["execute"] = product_types, execute
        return {"points": 6500, "points_after": 6500, "executed": 0, "errors": 0,
                "product_types": list(product_types), "renewals": []}

    monkeypatch.setattr("daily_checkin.rainyun_points.api_key", lambda: "key")
    monkeypatch.setattr("daily_checkin.rainyun_points.plan_renewals", fake_plan)
    assert main(["--data-dir", str(tmp_path), "run", "--renew",
                 "--renew-product-type", "rgs", "--execute"]) == 0
    out = capsys.readouterr().out
    assert '"renewal"' in out and '"results"' in out and '"points": 6500' in out
    assert seen == {"product_types": ["rgs"], "execute": True}


def test_run_renew_without_product_types_defaults_to_every_known_type(tmp_path, capsys, monkeypatch):
    _fake_runner(monkeypatch, [RunResult("test", "success")])
    seen = {}

    def fake_plan(client, *, product_types, execute):
        seen["product_types"] = product_types
        return {"points": 1, "points_after": 1, "executed": 0, "errors": 0,
                "product_types": list(product_types or ()), "renewals": []}

    monkeypatch.setattr("daily_checkin.rainyun_points.api_key", lambda: "key")
    monkeypatch.setattr("daily_checkin.rainyun_points.plan_renewals", fake_plan)
    assert main(["--data-dir", str(tmp_path), "run", "--renew"]) == 0
    assert seen["product_types"] is None


def test_run_renew_without_api_key_reports_error(tmp_path, capsys, monkeypatch):
    _fake_runner(monkeypatch, [RunResult("test", "success")])
    monkeypatch.setattr("daily_checkin.rainyun_points.api_key", lambda: None)
    assert main(["--data-dir", str(tmp_path), "run", "--renew"]) != 0
    out = capsys.readouterr().out
    assert "DAILY_CHECKIN_RAINYUN_API_KEY" in out and '"results"' in out


class WebTransport:
    """A stand-in for the rainyun page session's closed API action."""

    def rainyun_api(self, method, path, payload=None):
        return {"status": 200, "code": 200, "message": None, "data": {"Points": 6500}}


def _web_factory(monkeypatch, *, fail=False):
    opened = []

    class FakeFactory:
        def __init__(self, data_dir):
            pass

        @contextmanager
        def api_session(self, site):
            opened.append(site.id)
            if fail:
                raise CheckinError("failed", "Dedicated browser could not be opened")
            yield WebTransport()

    monkeypatch.setattr("daily_checkin.browser.BrowserFactory", FakeFactory)
    return opened


def _fake_plan(monkeypatch):
    seen = {}

    def fake_plan(client, **options):
        seen["client"] = client
        seen.update(options)
        return {"points": 6500, "points_after": 6500, "executed": 0, "errors": 0,
                "product_types": list(options.get("product_types") or []), "renewals": []}

    monkeypatch.setattr("daily_checkin.rainyun_points.plan_renewals", fake_plan)
    return seen


def test_run_renew_prefers_the_website_session(tmp_path, capsys, monkeypatch):
    assert main(["--data-dir", str(tmp_path), "init"]) == 0
    _fake_runner(monkeypatch, [RunResult("test", "success")])
    opened = _web_factory(monkeypatch)
    seen = _fake_plan(monkeypatch)
    assert main(["--data-dir", str(tmp_path), "run", "--renew"]) == 0
    out = capsys.readouterr().out
    assert '"channel": "web"' in out and opened == ["rainyun"]
    assert type(seen["client"]).__name__ == "RainyunWebClient"
    assert seen["execute"] is False


def test_run_renew_falls_back_to_the_api_key_report_without_a_live_session(tmp_path, capsys, monkeypatch):
    assert main(["--data-dir", str(tmp_path), "init"]) == 0
    _fake_runner(monkeypatch, [RunResult("test", "success")])
    _web_factory(monkeypatch, fail=True)
    seen = _fake_plan(monkeypatch)
    monkeypatch.setattr("daily_checkin.rainyun_points.api_key", lambda: "key")
    assert main(["--data-dir", str(tmp_path), "run", "--renew"]) == 0
    out = capsys.readouterr().out
    assert '"channel": "api"' in out
    assert type(seen["client"]).__name__ == "RainyunClient"


def test_run_renew_uses_the_api_key_when_the_rainyun_site_is_disabled(tmp_path, capsys, monkeypatch):
    assert main(["--data-dir", str(tmp_path), "init"]) == 0
    from daily_checkin.storage import Store

    Store(tmp_path).update_site("rainyun", enabled=False)
    _fake_runner(monkeypatch, [RunResult("test", "success")])
    opened = _web_factory(monkeypatch)
    _fake_plan(monkeypatch)
    monkeypatch.setattr("daily_checkin.rainyun_points.api_key", lambda: "key")
    assert main(["--data-dir", str(tmp_path), "run", "--renew"]) == 0
    out = capsys.readouterr().out
    assert opened == [] and '"channel": "api"' in out


def test_renew_web_reports_through_the_signed_in_session(tmp_path, capsys, monkeypatch):
    assert main(["--data-dir", str(tmp_path), "init"]) == 0
    opened = _web_factory(monkeypatch)
    seen = _fake_plan(monkeypatch)
    assert main(["--data-dir", str(tmp_path), "renew", "--web", "--days", "7",
                 "--threshold-days", "3"]) == 0
    out = capsys.readouterr().out
    assert '"channel": "web"' in out and opened == ["rainyun"]
    assert type(seen["client"]).__name__ == "RainyunWebClient"
    assert seen["days"] == 7 and seen["threshold_days"] == 3
    assert seen["execute"] is False


def test_renew_web_without_a_live_session_reports_and_stops(tmp_path, capsys, monkeypatch):
    assert main(["--data-dir", str(tmp_path), "init"]) == 0
    _web_factory(monkeypatch, fail=True)
    assert main(["--data-dir", str(tmp_path), "renew", "--web"]) == 2
    assert "sign in once" in capsys.readouterr().err


def test_renew_web_without_a_rainyun_site_reports_and_stops(tmp_path, capsys):
    assert main(["--data-dir", str(tmp_path), "renew", "--web"]) == 2
    assert "sign in once" in capsys.readouterr().err


def test_run_sends_digest_when_webhook_configured(tmp_path, capsys, monkeypatch):
    _fake_runner(monkeypatch, [RunResult("alpha", "success"), RunResult("beta", "needs_login")])
    monkeypatch.setenv("DAILY_CHECKIN_NOTIFY_WEBHOOK", "https://example.test/hook")
    sent = []

    def fake_send(url, title, body):
        sent.append((url, title, body))
        return True

    monkeypatch.setattr("daily_checkin.notify.send", fake_send)
    assert main(["--data-dir", str(tmp_path), "run"]) != 0
    assert sent and sent[0][0] == "https://example.test/hook"
    assert "1 ok, 1 need attention" in sent[0][1] and "beta: needs_login" in sent[0][2]


def test_run_digest_failure_never_fails_the_run(tmp_path, capsys, monkeypatch):
    _fake_runner(monkeypatch, [RunResult("test", "success")])
    monkeypatch.setenv("DAILY_CHECKIN_NOTIFY_WEBHOOK", "https://example.test/hook")
    monkeypatch.setattr("daily_checkin.notify.send", lambda url, title, body: False)
    assert main(["--data-dir", str(tmp_path), "run"]) == 0
    assert "webhook" in capsys.readouterr().err


def test_pythonw_missing_streams_do_not_break_uvicorn(tmp_path, monkeypatch):
    import sys
    import uvicorn

    def server(*args, **kwargs):
        assert sys.stdout is not None
        assert sys.stderr is not None
        # Windows NUL can report isatty=True; constructing the real formatter
        # verifies the actual background-start failure without opening a port.
        config = uvicorn.Config(args[0], **kwargs)
        assert config.host == "127.0.0.1"

    monkeypatch.setattr("uvicorn.run", server)
    monkeypatch.setattr("daily_checkin.web.create_app", lambda *args, **kwargs: object())
    handles = []
    try:
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdout", None)
            patch.setattr(sys, "stderr", None)
            assert main(["--data-dir", str(tmp_path), "serve"]) == 0
            handles = [sys.stdout, sys.stderr]
    finally:
        for handle in handles:
            if handle is not None:
                handle.close()
