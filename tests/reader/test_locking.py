import os
from pathlib import Path
import subprocess
import sys

import pytest

from daily_checkin.reader.locking import ProfileLock
from daily_checkin.reader.models import ReaderError


def test_lock_is_held_until_release_and_never_unlinks(tmp_path):
    path = tmp_path / "profile.lock"
    first = ProfileLock(path)
    first.acquire()
    with pytest.raises(ReaderError, match="profile_locked"):
        ProfileLock(path).acquire()
    first.release()
    assert path.exists()
    with ProfileLock(path):
        assert path.exists()
    first.release()


def test_distinct_profiles_do_not_block_each_other(tmp_path):
    with ProfileLock(tmp_path / "one.lock"), ProfileLock(tmp_path / "two.lock"):
        pass


def test_second_process_cannot_enter_locked_profile(tmp_path):
    path = tmp_path / "profile.lock"
    code = """
import sys
from pathlib import Path
from daily_checkin.reader.locking import ProfileLock
from daily_checkin.reader.models import ReaderError
try:
    with ProfileLock(Path(sys.argv[1])):
        pass
except ReaderError as error:
    sys.exit(23 if error.code == 'profile_locked' else 24)
"""
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"))
    with ProfileLock(path):
        result = subprocess.run([sys.executable, "-c", code, str(path)], env=env,
                                capture_output=True, timeout=10)
        assert result.returncode == 23, result.stderr.decode()
    result = subprocess.run([sys.executable, "-c", code, str(path)], env=env,
                            capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode()


def test_owned_child_exit_releases_descriptor_lock(tmp_path):
    path = tmp_path / "profile.lock"
    code = """
import sys
from pathlib import Path
from daily_checkin.reader.locking import ProfileLock
lock = ProfileLock(Path(sys.argv[1]))
lock.acquire()
print('locked', flush=True)
sys.stdin.read()
"""
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"))
    child = subprocess.Popen([sys.executable, "-c", code, str(path)], env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "locked"
        with pytest.raises(ReaderError, match="profile_locked"):
            ProfileLock(path).acquire()
    finally:
        child.kill()
        child.communicate(timeout=10)
    with ProfileLock(path):
        assert path.exists()
