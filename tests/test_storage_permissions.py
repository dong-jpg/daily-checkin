import csv
import ctypes
import io
import os
import re
import stat
import subprocess
from ctypes import wintypes
from types import SimpleNamespace

import pytest

from daily_checkin import storage
from daily_checkin.locking import ProcessLock
from daily_checkin.storage import Store, ensure_private_directory


@pytest.fixture(scope="module")
def windows_acl():
    if os.name != "nt":
        pytest.skip("Windows ACL integration test")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    pointer = ctypes.c_void_p
    dword = wintypes.DWORD
    advapi.GetFileSecurityW.argtypes = [wintypes.LPCWSTR, dword, pointer, dword, ctypes.POINTER(dword)]
    advapi.GetFileSecurityW.restype = wintypes.BOOL
    advapi.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, dword, pointer]
    advapi.SetFileSecurityW.restype = wintypes.BOOL
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, dword, ctypes.POINTER(pointer), ctypes.POINTER(dword),
    ]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        pointer, dword, dword, ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(dword),
    ]
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [pointer]
    kernel.LocalFree.restype = pointer
    identity = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True,
                              text=True, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
    sid = next(csv.reader(io.StringIO(identity.stdout.strip())))[-1]
    assert sid.startswith("S-1-")

    def read(path):
        size = dword()
        advapi.GetFileSecurityW(str(path), 4, None, 0, ctypes.byref(size))
        descriptor = ctypes.create_string_buffer(size.value)
        assert advapi.GetFileSecurityW(str(path), 4, descriptor, size.value, ctypes.byref(size))
        text = wintypes.LPWSTR()
        assert advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, 4, ctypes.byref(text), None,
        )
        try:
            return text.value
        finally:
            kernel.LocalFree(text)

    def write(path, sddl):
        descriptor = pointer()
        assert advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), None,
        )
        try:
            assert advapi.SetFileSecurityW(str(path), 4 | 0x80000000, descriptor)
        finally:
            kernel.LocalFree(descriptor)

    return SimpleNamespace(read=read, write=write, sid=sid,
                           broad=f"D:P(A;OICI;FA;;;WD)(A;OICI;FA;;;SY)(A;OICI;FA;;;{sid})")


def assert_private_acl(acl, path, *, protected=True):
    sddl = acl.read(path)
    if protected:
        assert sddl.startswith("D:P"), sddl
    aces = [ace.split(";") for ace in re.findall(r"\(([^)]+)\)", sddl)]
    assert {ace[-1] for ace in aces} == {"SY", acl.sid}, sddl
    assert all(ace[0] == "A" and ace[2] == "FA" for ace in aces), sddl


@pytest.mark.parametrize("preexisting", [False, True])
def test_windows_directory_is_private_even_when_it_already_exists(tmp_path, windows_acl, preexisting):
    data = tmp_path / "data"
    if preexisting:
        data.mkdir()
        windows_acl.write(data, windows_acl.broad)
    parent_acl = windows_acl.read(tmp_path)
    ensure_private_directory(data)
    assert_private_acl(windows_acl, data)
    assert windows_acl.read(tmp_path) == parent_acl


def test_windows_repairs_explicit_grants_on_owned_descendants(tmp_path, windows_acl):
    data = tmp_path / "data"
    nested = data / "profile"
    nested.mkdir(parents=True)
    private_file = nested / "synthetic-state.txt"
    private_file.write_text("synthetic fixture", encoding="ascii")
    for path in (data, nested, private_file):
        windows_acl.write(path, windows_acl.broad)
    ensure_private_directory(data)
    for path in (data, nested, private_file):
        assert_private_acl(windows_acl, path)


def test_windows_store_repairs_existing_database_grants(tmp_path, windows_acl):
    data = tmp_path / "data"
    database = Store(data).path
    windows_acl.write(database, windows_acl.broad)
    Store(data)
    assert_private_acl(windows_acl, database)


def test_windows_process_lock_created_directory_is_protected(tmp_path, windows_acl):
    data = tmp_path / "data"
    with ProcessLock(data / "execution.lock"):
        Store(data)
        assert_private_acl(windows_acl, data)
        assert_private_acl(windows_acl, data / "execution.lock")


def test_windows_failed_protection_is_retried_on_existing_directory(tmp_path, windows_acl, monkeypatch):
    data = tmp_path / "data"
    original = getattr(storage, "_protect_windows_path", None)
    calls = []

    def fail_once(path, *, directory):
        calls.append(path)
        if len(calls) == 1:
            raise RuntimeError("Cannot protect private storage permissions")
        return original(path, directory=directory)

    monkeypatch.setattr(storage, "_protect_windows_path", fail_once, raising=False)
    with pytest.raises(RuntimeError, match="Cannot protect private storage"):
        ensure_private_directory(data)
    assert data.is_dir()
    ensure_private_directory(data)
    assert calls == [data, data]
    assert_private_acl(windows_acl, data)


def test_windows_existing_permissions_are_rechecked(tmp_path, windows_acl):
    data = tmp_path / "data"
    ensure_private_directory(data)
    windows_acl.write(data, windows_acl.broad)
    ensure_private_directory(data)
    assert_private_acl(windows_acl, data)


def test_windows_permission_checks_do_not_spawn_processes(tmp_path, windows_acl, monkeypatch):
    def unexpected_process(*args, **kwargs):
        pytest.fail("Permission checks must not spawn a process")

    monkeypatch.setattr(subprocess, "run", unexpected_process)
    data = tmp_path / "data"
    Store(data)
    Store(data)
    assert_private_acl(windows_acl, data)


def test_windows_rejects_hardlinks_without_changing_external_file(tmp_path, windows_acl):
    data = tmp_path / "data"
    data.mkdir()
    external = tmp_path / "external.txt"
    external.write_text("synthetic external fixture", encoding="ascii")
    windows_acl.write(external, windows_acl.broad)
    before = windows_acl.read(external)
    (data / "alias.txt").hardlink_to(external)
    with pytest.raises(RuntimeError, match="Cannot protect private storage"):
        ensure_private_directory(data)
    assert windows_acl.read(external) == before


@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_windows_rejects_reparse_points_without_changing_target(tmp_path, windows_acl, kind):
    data = tmp_path / "data"
    data.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    windows_acl.write(external, windows_acl.broad)
    before = windows_acl.read(external)
    if kind == "junction":
        import _winapi
        _winapi.CreateJunction(str(external), str(data / "alias"))
    else:
        try:
            (data / "alias").symlink_to(external, target_is_directory=True)
        except OSError:
            pytest.skip("Creating symlinks requires Windows developer mode or privilege")
    with pytest.raises(RuntimeError, match="Cannot protect private storage"):
        ensure_private_directory(data)
    assert windows_acl.read(external) == before


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode integration test")
def test_posix_directory_and_database_modes_remain_private(tmp_path):
    data = tmp_path / "data"
    data.mkdir(mode=0o755)
    parent_mode = stat.S_IMODE(tmp_path.stat().st_mode)
    database = Store(data).path
    database.chmod(0o666)
    Store(data)
    assert stat.S_IMODE(data.stat().st_mode) == 0o700
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    assert stat.S_IMODE(tmp_path.stat().st_mode) == parent_mode
