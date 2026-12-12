import json
import os
import socket
import subprocess
import sys

import pytest

from daily_checkin.reader import browser_profile as profiles
from daily_checkin.reader.browser_profile import BrowserProfile
from daily_checkin.reader.models import ReaderError

BOOT = "12929f2d-48c2-4a49-bf9b-52a1440d99c5"
NEXT_BOOT = "ed7fe28f-1fa5-4537-8b58-009a310d9be1"


def owned_profile(tmp_path, monkeypatch, pid=42000):
    monkeypatch.setattr(profiles, "_boot_id", lambda: BOOT)
    profile = BrowserProfile(tmp_path / "dedicated")
    profile.prepare()
    profile.record_process(pid)
    (profile.path / "DevToolsActivePort").write_text(
        "9222\n/devtools/browser/01234567-aaaa-bbbb-cccc-012345678901", encoding="ascii"
    )
    return profile


def directory_evidence(path):
    return {p.name: os.readlink(p) if p.is_symlink() else p.read_bytes() for p in path.iterdir()}


def symlink_or_skip(path, target):
    try:
        path.symlink_to(target)
    except OSError as error:
        pytest.skip(f"Symbolic links unavailable: {type(error).__name__}")


def test_recover_matching_dead_process_preserves_profile_and_reading_data(tmp_path, monkeypatch):
    old = owned_profile(tmp_path, monkeypatch)
    (old.path / "Preferences").write_text("private browser setting", encoding="ascii")
    original_owner = (old.path / ".linuxdo-reader-profile").read_bytes()
    monkeypatch.setattr(profiles, "_pid_state", lambda pid: "dead")
    recovered = BrowserProfile(old.path)
    recovered.prepare()
    assert (old.path / "Preferences").read_text() == "private browser setting"
    assert (old.path / ".linuxdo-reader-profile").read_bytes() == original_owner
    assert not (old.path / "DevToolsActivePort").exists()
    assert not (old.path / ".linuxdo-reader-process").exists()
    assert recovered.profile_id == old.profile_id


@pytest.mark.parametrize("state", ["alive", "unknown"])
def test_same_boot_or_memory_resume_cannot_reclaim_running_or_unknown_process(
    tmp_path, monkeypatch, state,
):
    old = owned_profile(tmp_path, monkeypatch)
    before = directory_evidence(old.path)
    monkeypatch.setattr(profiles, "_pid_state", lambda pid: state)
    with pytest.raises(ReaderError, match="manual_close_required"):
        BrowserProfile(old.path).prepare()
    assert directory_evidence(old.path) == before


def test_changed_boot_recovers_dead_process_when_hostname_changed(tmp_path, monkeypatch):
    old = owned_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(profiles, "_boot_id", lambda: NEXT_BOOT)
    monkeypatch.setattr(profiles.socket, "gethostname", lambda: "new-cloud-hostname")
    monkeypatch.setattr(profiles, "_pid_state", lambda pid: "dead")
    BrowserProfile(old.path).prepare()
    assert not (old.path / ".linuxdo-reader-process").exists()


@pytest.mark.parametrize("state", ["alive", "unknown"])
def test_changed_boot_still_refuses_live_reused_or_unknown_pid(tmp_path, monkeypatch, state):
    old = owned_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(profiles, "_boot_id", lambda: NEXT_BOOT)
    monkeypatch.setattr(profiles, "_pid_state", lambda pid: state)
    before = directory_evidence(old.path)
    with pytest.raises(ReaderError, match="manual_close_required"):
        BrowserProfile(old.path).prepare()
    assert directory_evidence(old.path) == before


def test_different_host_without_reboot_proof_does_not_reclaim(tmp_path, monkeypatch):
    old = owned_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(profiles.socket, "gethostname", lambda: "another-host")
    monkeypatch.setattr(profiles, "_pid_state", lambda pid: "dead")
    before = directory_evidence(old.path)
    with pytest.raises(ReaderError, match="manual_close_required"):
        BrowserProfile(old.path).prepare()
    assert directory_evidence(old.path) == before


@pytest.mark.parametrize("mutation", ["unknown_owner", "different_profile", "legacy_pid",
                                      "invalid_boot", "invalid_pid", "truncated"])
def test_unproven_process_markers_are_left_untouched(tmp_path, monkeypatch, mutation):
    old = owned_profile(tmp_path, monkeypatch)
    marker = old.path / ".linuxdo-reader-process"
    record = json.loads(marker.read_text())
    if mutation == "unknown_owner":
        record["owner"] = "another-tool"
    elif mutation == "different_profile":
        record["profile_id"] = "0" * 32
    elif mutation == "invalid_boot":
        record["boot_id"] = "not-a-boot-uuid"
    elif mutation == "invalid_pid":
        record["pid"] = -1
    marker.write_text("42000" if mutation == "legacy_pid" else
                      "{" if mutation == "truncated" else json.dumps(record))
    monkeypatch.setattr(profiles, "_pid_state", lambda pid: "dead")
    before = directory_evidence(old.path)
    with pytest.raises(ReaderError, match="manual_close_required"):
        BrowserProfile(old.path).prepare()
    assert directory_evidence(old.path) == before


@pytest.mark.parametrize("known_owner", [False, True])
def test_unattributed_endpoint_or_singleton_refused(tmp_path, known_owner):
    if known_owner:
        BrowserProfile(tmp_path).prepare()
    (tmp_path / "DevToolsActivePort").write_text("9222\n/devtools/browser/orphan")
    before = directory_evidence(tmp_path)
    with pytest.raises(ReaderError, match="manual_close_required"):
        BrowserProfile(tmp_path).prepare()
    assert directory_evidence(tmp_path) == before


def test_linux_singletons_only_unlink_owned_entries_not_external_targets(tmp_path, monkeypatch):
    old = owned_profile(tmp_path, monkeypatch)
    external = tmp_path / "other-dir"
    external.mkdir()
    target = external / "SingletonSocket"
    target.write_text("do not remove", encoding="ascii")
    symlink_or_skip(old.path / "SingletonLock", f"{socket.gethostname()}-42000")
    symlink_or_skip(old.path / "SingletonCookie", "123456789")
    symlink_or_skip(old.path / "SingletonSocket", target)
    monkeypatch.setattr(profiles, "_pid_state", lambda pid: "dead")
    BrowserProfile(old.path).prepare()
    assert target.read_text() == "do not remove"
    assert sorted(p.name for p in old.path.iterdir()) == [".linuxdo-reader-profile"]


@pytest.mark.parametrize("kind", ["wrong_pid", "regular_file", "orphan_socket"])
def test_unknown_singleton_ownership_blocks_all_cleanup(tmp_path, monkeypatch, kind):
    old = owned_profile(tmp_path, monkeypatch)
    if kind == "wrong_pid":
        symlink_or_skip(old.path / "SingletonLock", f"{socket.gethostname()}-12345")
    elif kind == "regular_file":
        (old.path / "SingletonLock").write_text(f"{socket.gethostname()}-42000")
    else:
        symlink_or_skip(old.path / "SingletonSocket", tmp_path / "SingletonSocket")
    monkeypatch.setattr(profiles, "_pid_state", lambda pid: "dead")
    before = directory_evidence(old.path)
    with pytest.raises(ReaderError, match="manual_close_required"):
        BrowserProfile(old.path).prepare()
    assert directory_evidence(old.path) == before


def test_clean_legacy_profile_upgrades_but_legacy_process_does_not(tmp_path):
    marker = tmp_path / ".linuxdo-reader-profile"
    marker.write_text("LinuxDoReader dedicated profile\n", encoding="ascii")
    process = tmp_path / ".linuxdo-reader-process"
    process.write_text("42000", encoding="ascii")
    before = directory_evidence(tmp_path)
    with pytest.raises(ReaderError, match="manual_close_required"):
        BrowserProfile(tmp_path).prepare()
    assert directory_evidence(tmp_path) == before
    process.unlink()
    BrowserProfile(tmp_path).prepare()
    assert json.loads(marker.read_text())["owner"] == "linuxdo-reader"


def test_replaced_launch_marker_is_not_deleted_by_previous_owner(tmp_path, monkeypatch):
    old = owned_profile(tmp_path, monkeypatch)
    marker = old.path / ".linuxdo-reader-process"
    record = json.loads(marker.read_text())
    record["launch_id"] = "0" * 32
    marker.write_text(json.dumps(record), encoding="ascii")
    before = directory_evidence(old.path)
    with pytest.raises(ReaderError, match="manual_close_required"):
        old.release_after_exit()
    assert directory_evidence(old.path) == before


def test_changed_profile_owner_is_not_deleted_by_previous_owner(tmp_path, monkeypatch):
    old = owned_profile(tmp_path, monkeypatch)
    marker = old.path / ".linuxdo-reader-profile"
    marker.write_text("unrecognized profile owner", encoding="ascii")
    before = directory_evidence(old.path)
    with pytest.raises(ReaderError, match="manual_close_required"):
        old.release_after_exit()
    assert directory_evidence(old.path) == before


def test_symlink_process_marker_never_changes_external_file(tmp_path, monkeypatch):
    old = owned_profile(tmp_path, monkeypatch)
    marker = old.path / ".linuxdo-reader-process"
    target = tmp_path / "external-marker"
    original = marker.read_bytes()
    target.write_bytes(original)
    marker.unlink()
    symlink_or_skip(marker, target)
    monkeypatch.setattr(profiles, "_pid_state", lambda pid: "dead")
    with pytest.raises(ReaderError, match="manual_close_required"):
        BrowserProfile(old.path).prepare()
    assert target.read_bytes() == original
    assert marker.is_symlink()


def test_pid_probe_never_terminates_a_live_process():
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read(1)"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        assert profiles._pid_state(child.pid) == "alive"
        assert child.poll() is None
        child.communicate(b"x", timeout=5)
        assert profiles._pid_state(child.pid) == "dead"
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)
