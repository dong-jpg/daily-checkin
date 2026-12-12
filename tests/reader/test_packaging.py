import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import zipfile

import pytest


@pytest.fixture(scope="module")
def built_distributions(tmp_path_factory):
    source = Path(__file__).resolve().parents[2]
    project = tmp_path_factory.mktemp("packaging")
    for name in ("pyproject.toml", "README.md", "MANIFEST.in"):
        if (source / name).exists():
            shutil.copy2(source / name, project / name)
    for name in ("src", "tests", "scripts", "docs", "deploy"):
        shutil.copytree(
            source / name,
            project / name,
            ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"),
        )
    # A fresh tree prevents a stale setuptools SOURCES.txt from hiding missing files.
    result = subprocess.run(
        [sys.executable, "-m", "build", "--sdist", "--wheel", "--no-isolation"],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return project / "dist"


def test_sdist_includes_documented_setup_and_test_support(built_distributions):
    with tarfile.open(next(built_distributions.glob("*.tar.gz"))) as archive:
        members = {name.partition("/")[2] for name in archive.getnames()}
    required = {
        "README.md",
        "scripts/start.ps1",
        "tests/reader/fakes.py",
        "tests/reader/fixtures/discourse.html",
        "tests/reader/test_packaging.py",
        "docs/reader/validation.md",
        "deploy/systemd/linuxdo-reader-wake.service",
    }
    source = Path(__file__).resolve().parents[2]
    required.update(path.relative_to(source).as_posix() for path in (source / "docs").rglob("*.md"))
    assert not (required - members), f"Missing from sdist: {sorted(required - members)}"


def test_wheel_includes_browser_probe_and_dashboard_assets(built_distributions):
    with zipfile.ZipFile(next(built_distributions.glob("*.whl"))) as archive:
        members = set(archive.namelist())
    required = {
        "daily_checkin/reader/page_probe.js",
        "daily_checkin/reader/static/index.html",
        "daily_checkin/reader/static/app.js",
        "daily_checkin/reader/static/styles.css",
    }
    assert not (required - members), f"Missing from wheel: {sorted(required - members)}"
