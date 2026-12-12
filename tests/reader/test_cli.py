import json
import os
from pathlib import Path
import socket
import subprocess
import sys

import pytest
import uvicorn

from daily_checkin.reader.cli import main


def test_help_is_local(capsys):
    assert main(["--help"]) == 0
    assert "serve" in capsys.readouterr().out


def test_status_of_new_directory_does_not_create_profile(tmp_path, capsys):
    assert main(["--data-dir", str(tmp_path), "status"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["browser_open"] is False
    assert result["run"] is None
    assert not (tmp_path / "browser-profile").exists()


def test_invalid_port_is_rejected_without_starting_server(tmp_path, capsys):
    assert main(["--data-dir", str(tmp_path), "serve", "--port", "0"]) == 2
    assert "port" in capsys.readouterr().err.lower()


def test_invalid_browser_is_rejected(capsys):
    assert main(["serve", "--browser", "firefox"]) == 2
    assert "browser" in capsys.readouterr().err


def test_server_has_bounded_graceful_shutdown_and_starts_no_browser(tmp_path, monkeypatch):
    captured = {}

    def inspect_server(server, sockets):
        captured["timeout"] = server.config.timeout_graceful_shutdown
        captured["address"] = sockets[0].getsockname()[0]

    monkeypatch.setattr(uvicorn.Server, "run", inspect_server)
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    assert main(["--data-dir", str(tmp_path), "serve", "--port", str(port)]) == 0
    assert captured == {"timeout": 5, "address": "127.0.0.1"}
    assert not (tmp_path / "browser-profile").exists()


@pytest.mark.parametrize("command", [
    ["run-once", "--trigger-id", "activation:example"], ["watch-wake"],
])
def test_automated_commands_require_opt_in_and_do_not_create_data(tmp_path, capsys, command):
    data = tmp_path / "unused"
    assert main(["--data-dir", str(data), *command]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "skipped"
    assert result["reason"] == "disabled"
    assert not data.exists()


def test_run_once_persists_activation_deduplication_without_a_browser(tmp_path, capsys):
    command = ["--data-dir", str(tmp_path), "run-once", "--enabled",
               "--trigger-id", "ready:event-1"]
    assert main(command) == 0
    assert json.loads(capsys.readouterr().out)["reason"] == "identity_unknown"
    assert main(command) == 0
    assert json.loads(capsys.readouterr().out)["reason"] == "duplicate_trigger"
    assert not (tmp_path / "browser-profile").exists()


@pytest.mark.parametrize("extra", [
    ["--max-run-seconds", "0"], ["--daily-budget-seconds", "-1"],
    ["--category-id", "4", "--category-id", "4"], ["--max-posts", "0"],
    ["--dwell-seconds", "nan"],
])
def test_invalid_reading_options_fail_before_creating_data(tmp_path, capsys, extra):
    data = tmp_path / "unused"
    assert main(["--data-dir", str(data), "run-once", "--enabled",
                 "--trigger-id", "event:1", *extra]) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "invalid_options"
    assert not data.exists()


def test_run_once_requires_a_stable_valid_trigger_id(tmp_path, capsys):
    data = tmp_path / "unused"
    assert main(["--data-dir", str(data), "run-once", "--enabled",
                 "--trigger-id", "invalid/id"]) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "invalid_request"
    assert not data.exists()


def test_run_once_cli_delivers_browser_and_reading_boundaries(tmp_path, monkeypatch, capsys):
    from daily_checkin.reader import runner

    captured = {}

    async def run(data_dir, **kwargs):
        captured.update(kwargs, data_dir=data_dir)
        return {"status": "completed", "reason": "post_budget", "run_id": "example"}

    monkeypatch.setattr(runner, "run_once", run)
    executable = tmp_path / "chromium"
    assert main([
        "--data-dir", str(tmp_path), "run-once", "--enabled", "--trigger-id", "resume:abc",
        "--browser", "chromium", "--executable-path", str(executable), "--headless",
        "--max-run-seconds", "300", "--daily-budget-seconds", "900", "--max-posts", "10",
        "--rest-after-seconds", "120", "--rest-seconds", "30", "--dwell-seconds", "4.5",
        "--source", "unread", "--category-id", "2", "--category-id", "4",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["reason"] == "post_budget"
    assert captured["data_dir"] == tmp_path
    assert captured["trigger_id"] == "resume:abc"
    assert captured["enabled"] is True and captured["headless"] is True
    assert captured["channel"] == "chromium" and captured["executable_path"] == executable
    options = captured["options"]
    assert (options.max_run_seconds, options.daily_budget_seconds, options.max_posts) == (
        300, 900, 10,
    )
    assert (options.rest_after_seconds, options.rest_seconds, options.dwell_seconds) == (
        120, 30, 4.5,
    )
    assert options.source == "unread" and options.category_ids == (2, 4)


def test_watch_wake_prints_each_result_once(tmp_path, monkeypatch, capsys):
    from daily_checkin.reader import wake

    async def watch(data_dir, **kwargs):
        assert data_dir == tmp_path
        assert kwargs["poll_interval"] == 10 and kwargs["resume_gap"] == 60
        result = {"trigger_id": None, "status": "skipped", "reason": "busy", "run_id": None}
        kwargs["on_result"](result)
        return result

    monkeypatch.setattr(wake, "watch_wakes", watch)
    assert main(["--data-dir", str(tmp_path), "watch-wake", "--enabled",
                 "--poll-interval", "10", "--resume-gap", "60"]) == 0
    assert json.loads(capsys.readouterr().out)["reason"] == "busy"


def test_worker_failure_returns_nonzero_without_leaking_exception(tmp_path, monkeypatch, capsys):
    from daily_checkin.reader import runner

    async def fail(*_args, **_kwargs):
        raise RuntimeError("private browser diagnostic")

    monkeypatch.setattr(runner, "run_once", fail)
    assert main(["--data-dir", str(tmp_path), "run-once", "--enabled",
                 "--trigger-id", "event:1"]) == 2
    output = capsys.readouterr()
    assert json.loads(output.out) == {
        "status": "failed", "reason": "internal_error", "run_id": None,
    }
    assert "private" not in output.out + output.err


@pytest.mark.parametrize(("signal_name", "exit_code"), [("SIGINT", 130), ("SIGTERM", 143)])
def test_worker_signals_wait_for_async_cleanup(tmp_path, signal_name, exit_code):
    script = """
import asyncio
from pathlib import Path
import signal
import sys
from daily_checkin.reader import runner
from daily_checkin.reader.cli import main

async def run(*args, **kwargs):
    try:
        signal.raise_signal(getattr(signal, sys.argv[1]))
        await asyncio.sleep(30)
    finally:
        await asyncio.sleep(0.01)
        Path('cleaned').write_text('yes')

runner.run_once = run
raise SystemExit(main(['run-once', '--enabled', '--trigger-id', 'event:signal']))
"""
    env = os.environ.copy()
    source = str(Path(__file__).resolve().parents[2] / "src")
    env["PYTHONPATH"] = source + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-c", script, signal_name], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    assert result.returncode == exit_code, result.stderr
    assert (tmp_path / "cleaned").read_text() == "yes"
    assert json.loads(result.stdout)["reason"] == "interrupted"
