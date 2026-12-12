from pathlib import Path

from daily_checkin.reader import config


def test_windows_defaults_preserve_existing_data_location(monkeypatch, tmp_path):
    monkeypatch.setattr(config.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert config.default_data_dir() == tmp_path / "LinuxDoReader"
    assert config.default_browser_channel() == "msedge"


def test_linux_defaults_use_absolute_xdg_path(monkeypatch, tmp_path):
    monkeypatch.setattr(config.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "windows"))
    assert config.default_data_dir() == tmp_path / "linuxdo-reader"
    assert config.default_browser_channel() == "chromium"


def test_linux_ignores_relative_xdg_path(monkeypatch, tmp_path):
    monkeypatch.setattr(config.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", "relative-data")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert config.default_data_dir() == tmp_path / ".local" / "share" / "linuxdo-reader"


def test_linux_without_xdg_uses_home_data(monkeypatch, tmp_path):
    monkeypatch.setattr(config.sys, "platform", "linux")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert config.default_data_dir() == tmp_path / ".local" / "share" / "linuxdo-reader"
