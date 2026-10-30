import subprocess
import sys

import pytest

from daily_checkin.locking import BusyError, ProcessLock


def test_lock_releases_after_exception(tmp_path):
    path = tmp_path / "run.lock"
    with pytest.raises(RuntimeError):
        with ProcessLock(path):
            raise RuntimeError("test")
    with ProcessLock(path):
        pass


def test_two_holders_are_rejected(tmp_path):
    path = tmp_path / "run.lock"
    with ProcessLock(path):
        with pytest.raises(BusyError):
            with ProcessLock(path):
                pass


def test_lock_is_cross_process(tmp_path):
    path = tmp_path / "run.lock"
    code = (
        "import sys; from pathlib import Path; from daily_checkin.locking import ProcessLock, BusyError\n"
        "try:\n with ProcessLock(Path(sys.argv[1])): pass\n"
        "except BusyError: sys.exit(23)\n"
    )
    with ProcessLock(path):
        result = subprocess.run([sys.executable, "-c", code, str(path)], capture_output=True, text=True)
    assert result.returncode == 23, result.stderr
