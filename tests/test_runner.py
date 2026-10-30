from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from daily_checkin.locking import BusyError, ProcessLock
from daily_checkin.models import Challenge, CheckinError, Identity, Observation, SiteConfig
from daily_checkin.runner import Runner
from daily_checkin.storage import Store

NOW = datetime(2026, 10, 30, 2, tzinfo=timezone.utc)
DAY = "2026-10-30"


class Scenario:
    def __init__(self):
        self.uid = "7"
        self.statuses = [Observation("due", day=DAY)]
        self.submission = Observation("success", day=DAY, reward=5)
        self.submissions = []
        self.opens = 0
        self.identity_error = None
        self.on_status = None
        self.challenge = None

    def identity(self):
        if self.identity_error:
            raise self.identity_error
        return Identity(self.uid)

    def status(self, day):
        if self.on_status:
            self.on_status()
        result = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if isinstance(result, Exception):
            raise result
        return result

    def submit(self, day, *, token=None):
        self.submissions.append((day, token))
        if isinstance(self.submission, Exception):
            raise self.submission
        return self.submission

    def detect_challenge(self):
        return self.challenge


class Factory:
    def __init__(self, scenario):
        self.scenario = scenario

    @contextmanager
    def open(self, site):
        self.scenario.opens += 1
        yield self.scenario

    def login(self, site, *, timeout=300):
        return Identity(self.scenario.uid)


@pytest.fixture
def setup(tmp_path):
    store = Store(tmp_path)
    store.upsert_sites([SiteConfig("test", "Test", "https://example.com", expected_uid="7")])
    scenario = Scenario()
    runner = Runner(store, Factory(scenario), clock=lambda: NOW, adapter_factory=lambda site, transport: transport)
    return store, scenario, runner


def test_dry_run_never_submits_or_claims_attempt(setup):
    store, scenario, runner = setup
    result = runner.run()[0]
    assert result.state == "ready"
    assert not scenario.submissions
    record = store.receipt("test", "7", DAY)
    assert record is None or record["attempts"] == 0


def test_expected_identity_required_even_if_browser_logged_in(tmp_path):
    store = Store(tmp_path)
    store.upsert_sites([SiteConfig("test", "Test", "https://example.com")])
    scenario = Scenario()
    runner = Runner(store, Factory(scenario), clock=lambda: NOW, adapter_factory=lambda s, t: t)
    assert runner.run(execute=True)[0].state == "needs_login"
    assert scenario.opens == 0


def test_wrong_identity_never_mutates(setup):
    _, scenario, runner = setup
    scenario.uid = "8"
    assert runner.run(execute=True)[0].state == "identity_mismatch"
    assert not scenario.submissions


def test_confirmed_status_skips_submission(setup):
    _, scenario, runner = setup
    scenario.statuses = [Observation("already", day=DAY)]
    assert runner.run(execute=True)[0].state == "already"
    assert not scenario.submissions


def test_pending_persisted_before_post(setup):
    store, scenario, runner = setup
    original = scenario.submit

    def check(day, *, token=None):
        assert store.receipt("test", "7", DAY)["state"] == "pending"
        return original(day, token=token)

    scenario.submit = check
    assert runner.run(execute=True)[0].state == "success"
    assert len(scenario.submissions) == 1


def test_crash_or_timeout_is_unknown_and_never_replayed(setup):
    store, scenario, runner = setup
    scenario.submission = TimeoutError("sensitive request token")
    assert runner.run(execute=True)[0].state == "uncertain"
    assert store.receipt("test", "7", DAY)["state"] == "uncertain"
    again = Runner(store, Factory(scenario), clock=lambda: NOW + timedelta(minutes=20),
                   adapter_factory=lambda s, t: t)
    assert again.run(execute=True)[0].state == "uncertain"
    assert len(scenario.submissions) == 1
    assert "sensitive" not in repr(store.latest_results())


def test_unknown_reconciles_to_already_without_post(setup):
    store, scenario, runner = setup
    store.begin_attempt("test", "7", DAY, NOW.timestamp() - 20)
    scenario.statuses = [Observation("already", day=DAY)]
    assert runner.run(execute=True)[0].state == "already"
    assert not scenario.submissions


def test_login_failure_cannot_erase_pending(setup):
    store, scenario, runner = setup
    store.begin_attempt("test", "7", DAY, NOW.timestamp() - 20)
    scenario.identity_error = CheckinError("needs_login", "session expired")
    runner.run(execute=True)
    assert store.receipt("test", "7", DAY)["state"] in {"pending", "uncertain"}
    scenario.identity_error = None
    assert runner.run(execute=True)[0].state == "uncertain"
    assert not scenario.submissions


def test_disabled_site_and_changed_config_never_mutate(setup):
    store, scenario, runner = setup
    scenario.on_status = lambda: store.update_site("test", enabled=False)
    assert runner.run(execute=True)[0].state == "skipped"
    assert not scenario.submissions


def test_day_rollover_before_post_is_rejected(setup):
    _, scenario, runner = setup
    times = iter([NOW, NOW + timedelta(days=1), NOW + timedelta(days=1)])
    runner.clock = lambda: next(times, NOW + timedelta(days=1))
    assert runner.run(execute=True)[0].state == "skipped"
    assert not scenario.submissions


def test_wrong_date_receipt_not_success(setup):
    _, scenario, runner = setup
    scenario.submission = Observation("success", day="2026-10-29", reward=5)
    assert runner.run(execute=True)[0].state == "uncertain"


def test_unknown_submission_can_be_reconciled_by_read(setup):
    _, scenario, runner = setup
    scenario.statuses = [Observation("due", day=DAY), Observation("already", day=DAY)]
    scenario.submission = Observation("uncertain")
    assert runner.run(execute=True)[0].state == "already"
    assert len(scenario.submissions) == 1


def test_solver_is_never_called_for_read_only(setup):
    _, scenario, runner = setup
    scenario.challenge = Challenge("https://example.com/profile", "0x-test")

    class NoSolver:
        def solve(self, *args):
            raise AssertionError("must not call")

    runner.solver = NoSolver()
    runner.run(execute=False)
    assert not scenario.submissions


def test_challenge_with_disabled_solver_requires_human(setup):
    _, scenario, runner = setup
    scenario.challenge = Challenge("https://example.com/profile", "0x-test")
    assert runner.run(execute=True)[0].state == "needs_verification"
    assert not scenario.submissions


def test_solver_token_is_consumed_once_and_not_persisted(setup):
    store, scenario, runner = setup
    store.update_site("test", solver="solverq")
    scenario.challenge = Challenge("https://example.com/profile", "0x-test")

    class Solver:
        def solve(self, site, challenge):
            return "NEVER-PERSIST-ME"

    runner.solver = Solver()
    assert runner.run(execute=True)[0].state == "success"
    assert scenario.submissions == [(DAY, "NEVER-PERSIST-ME")]
    assert "NEVER-PERSIST-ME" not in repr(store.latest_results())


def test_global_lock_covers_run_and_login(setup):
    store, _, runner = setup
    with ProcessLock(store.data_dir / "execution.lock"):
        with pytest.raises(BusyError):
            runner.run(execute=True)
        with pytest.raises(BusyError):
            runner.login("test")


def test_login_binds_only_matching_explicit_account(setup):
    store, scenario, runner = setup
    assert runner.login("test").uid == "7"
    scenario.uid = "8"
    with pytest.raises(CheckinError):
        runner.login("test")
    assert store.get_site("test").expected_uid == "7"


def test_finite_preflight_failures_and_cooldown(setup):
    store, scenario, runner = setup
    scenario.identity_error = TimeoutError("private URL")
    for index in range(3):
        at = NOW + timedelta(minutes=index * 20)
        runner.clock = lambda at=at: at
        assert runner.run(execute=True)[0].state == "failed"
        opened = scenario.opens
        runner.run(execute=True)
        assert scenario.opens == opened
    runner.clock = lambda: NOW + timedelta(hours=4)
    runner.run(execute=True)
    assert scenario.opens == 3
    assert store.receipt("test", "7", DAY)["attempts"] == 3


def test_failed_site_does_not_abort_other_sites(setup):
    store, _, runner = setup
    store.upsert_sites([SiteConfig("second", "Second", "https://two.example")])
    assert len(runner.run(execute=True)) == 2


def test_unconfirmed_read_does_not_manufacture_unknown_submission(setup):
    store, scenario, runner = setup
    scenario.statuses = [Observation("uncertain", day=DAY)]
    assert runner.run(execute=True)[0].state == "failed"
    assert store.receipt("test", "7", DAY)["state"] == "failed"
    scenario.statuses = [Observation("due", day=DAY)]
    runner.clock = lambda: NOW + timedelta(minutes=20)
    assert runner.run(execute=True)[0].state == "success"
    assert len(scenario.submissions) == 1


def test_unknown_identity_read_is_retryable_not_a_lost_post(setup):
    store, scenario, runner = setup
    scenario.identity_error = CheckinError("uncertain", "unrecognized response")
    assert runner.run(execute=True)[0].state == "failed"
    assert store.receipt("test", "7", DAY)["state"] == "failed"
