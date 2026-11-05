import json
import socket

import uvicorn

from linuxdo_reader.cli import main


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
