from dataclasses import FrozenInstanceError

import pytest

from daily_checkin.reader.config import default_data_dir
from daily_checkin.reader.models import (
    Evidence,
    Identity,
    PageSnapshot,
    PostKey,
    ReaderError,
    RunOptions,
    Topic,
)


def test_records_are_frozen_and_defaults_are_bounded():
    identity = Identity(7, "reader")
    assert identity.origin == "https://linux.do"
    with pytest.raises(FrozenInstanceError):
        identity.username = "other"
    options = RunOptions()
    options.validate()
    assert (options.max_run_seconds, options.rest_after_seconds) == (1200, 600)
    assert (options.rest_seconds, options.daily_budget_seconds) == (300, 3600)
    assert sorted([PostKey(2, 1), PostKey(1, 3)]) == [PostKey(1, 3), PostKey(2, 1)]


def test_unread_source_and_independent_category_filter():
    RunOptions(source="unread").validate()
    RunOptions(source="latest", category_ids=(1, 3)).validate()
    with pytest.raises((ValueError, ReaderError)):
        RunOptions(source="categories", category_ids=(1,)).validate()


def test_extremely_large_numeric_inputs_are_rejected_as_safe_errors():
    with pytest.raises(ReaderError, match="invalid_options"):
        RunOptions(dwell_seconds=10**1000).validate()
    with pytest.raises(ReaderError, match="invalid_request"):
        Evidence("restriction", 1000, wait_seconds=10**1000)


@pytest.mark.parametrize("value", [True, False, 0, -1, 1.5, "1", 2**64])
def test_ids_are_positive_bounded_integers(value):
    with pytest.raises((ValueError, ReaderError)):
        Identity(value, "reader")
    with pytest.raises((ValueError, ReaderError)):
        PostKey(1, value)


@pytest.mark.parametrize("kwargs", [
    {"max_run_seconds": True}, {"rest_seconds": -1},
    {"daily_budget_seconds": float("inf")}, {"max_posts": 0},
    {"source": "https://evil.example"}, {"category_ids": (True,)},
    {"category_ids": tuple(range(1, 1002))}, {"dwell_seconds": float("nan")},
    {"dwell_seconds": -0.1}, {"dwell_seconds": True},
])
def test_options_reject_malformed_values(kwargs):
    with pytest.raises((ValueError, ReaderError)):
        RunOptions(**kwargs).validate()


@pytest.mark.parametrize("factory", [
    lambda: Identity(1, ""),
    lambda: Identity(1, "reader", "https://other.example"),
    lambda: Topic(1, True, 3),
    lambda: Topic(1, 1, -3),
    lambda: Evidence("unknown", 1),
    lambda: Evidence("acknowledged", 1, 1, (True,)),
    lambda: Evidence("observed", float("nan")),
    lambda: Evidence("restriction", 1, wait_seconds=float("inf")),
    lambda: Evidence("restriction", 1, reason="secret_cookie=value"),
    lambda: Evidence("observed", 1, 1, tuple(range(1, 10002))),
    lambda: Evidence("visibility", 1, visibility="invented"),
    lambda: Evidence("network_error", 1, status=True),
    lambda: Evidence("uncertain", 1, duration_ms=-1),
])
def test_payloads_reject_invalid_or_unbounded_data(factory):
    with pytest.raises((ValueError, ReaderError)):
        factory()


def test_snapshot_validates_booleans_and_immutable_post_numbers():
    snapshot = PageSnapshot(1, (1, 3), (3,), True, False, False, "visible", None)
    assert snapshot.visible_posts == (1, 3)
    with pytest.raises((ValueError, ReaderError)):
        PageSnapshot(1, (1,), (), 1, False, False, "visible", None)


def test_reason_errors_do_not_expose_arbitrary_exception_text():
    error = ReaderError("identity_mismatch")
    assert error.code == str(error) == "identity_mismatch"
    assert ReaderError("raw password=secret").code == "internal_error"


def test_windows_default_runtime_uses_local_app_data(monkeypatch, tmp_path):
    monkeypatch.setattr("daily_checkin.reader.config.sys.platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert default_data_dir() == tmp_path / "LinuxDoReader"
    assert not (tmp_path / "LinuxDoReader").exists()
