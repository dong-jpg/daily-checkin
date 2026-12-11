import json

from daily_checkin.cli import main
from daily_checkin.models import RunResult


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
