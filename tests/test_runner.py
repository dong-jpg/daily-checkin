from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from daily_checkin import sub2api_lottery
from daily_checkin.locking import BusyError, ProcessLock
from daily_checkin.models import Challenge, CheckinError, HttpResponse, Identity, Observation, SiteConfig
from daily_checkin.runner import Runner
from daily_checkin.storage import Store

NOW = datetime(2026, 10, 30, 2, tzinfo=timezone.utc)
DAY = "2026-10-30"


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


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


@pytest.mark.parametrize("confirmed", [False, True])
def test_read_only_recovers_after_preflight_cap_but_honors_http_cooldown(setup, confirmed):
    store, _, _ = setup
    clock = Clock()
    calls = []

    class HttpScenario(Scenario):
        healthy = False

        def request(self, method, path, *, json_body=None, headers=None):
            calls.append((method, path))
            assert method == "GET", "Status recovery must never submit"
            if not self.healthy:
                if len(calls) < 3:
                    raise TimeoutError("PRIVATE-REQUEST")
                return HttpResponse(429, {}, headers={"Retry-After": "900"})
            if path == "/api/user/self":
                return HttpResponse(200, {"success": True, "data": {"id": 7}})
            return HttpResponse(200, {"success": True, "data": {
                "enabled": True, "stats": {"checked_in_today": confirmed,
                    "records": [{"checkin_date": DAY}] if confirmed else []},
            }})

    scenario = HttpScenario()
    runner = Runner(store, Factory(scenario), clock=clock)
    for index, expected in enumerate(["failed", "failed", "rate_limited"]):
        if index:
            clock.advance(1200)
        assert runner.run(execute=True)[0].state == expected
    assert store.receipt("test", "7", DAY)["attempts"] == 3
    scenario.healthy = True
    assert not store.can_read("test", "7", clock().timestamp())
    assert runner.run(execute=False)[0].state == "rate_limited"
    assert len(calls) == 3 and scenario.opens == 3

    clock.advance(900)
    assert store.can_read("test", "7", clock().timestamp())
    assert not store.can_attempt("test", "7", DAY, clock().timestamp())
    result = runner.run(execute=False)[0]
    assert result.state == ("already" if confirmed else "ready")
    assert result.reward is None
    assert len(calls) == 5 and scenario.opens == 4
    assert store.receipt("test", "7", DAY)["attempts"] == 3
    assert runner.run(execute=True)[0].state == ("already" if confirmed else "skipped")
    assert len(calls) == 5 and scenario.submissions == []


def test_read_only_is_allowed_during_default_mutation_cooldown(setup):
    store, scenario, runner = setup
    scenario.identity_error = TimeoutError("PRIVATE-REQUEST")
    assert runner.run(execute=True)[0].state == "failed"
    assert store.can_read("test", "7", NOW.timestamp())
    assert not store.can_attempt("test", "7", DAY, NOW.timestamp())
    scenario.identity_error = None
    assert runner.run(execute=False)[0].state == "ready"
    assert store.receipt("test", "7", DAY)["attempts"] == 1
    assert runner.run(execute=True)[0].state == "skipped"
    assert scenario.opens == 2 and scenario.submissions == []


def test_failed_site_does_not_abort_other_sites(setup):
    store, _, runner = setup
    store.upsert_sites([SiteConfig("second", "Second", "https://two.example")])
    assert len(runner.run(execute=True)) == 2


def test_site_deleted_mid_run_is_skipped_not_crashed(setup):
    store, _, runner = setup
    store.upsert_sites([SiteConfig("second", "Second", "https://two.example", expected_uid="7")])

    def delete_second():
        store.delete_site("second")

    _, scenario, _ = setup
    scenario.on_status = delete_second
    results = runner.run(execute=True)
    assert [result.site_id for result in results] == ["test", "second"]
    assert results[1].state == "skipped"


def test_login_of_deleted_site_is_a_safe_error(setup):
    store, _, runner = setup
    store.delete_site("test")
    with pytest.raises(CheckinError):
        runner.login("test")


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


@pytest.mark.parametrize("as_error", [False, True])
def test_pending_rate_limit_preserves_barrier_and_blocks_reads_after_restart(setup, as_error):
    store, scenario, runner = setup
    assert store.begin_attempt("test", "7", DAY, NOW.timestamp() - 60)
    scenario.statuses = [CheckinError("rate_limited", "PRIVATE-PROVIDER-KEY", retry_after=3600)
                         if as_error else Observation("rate_limited", day=DAY, retry_after=3600)]
    runner.run(execute=True)
    receipt = store.receipt("test", "7", DAY)
    assert receipt["state"] == "uncertain"
    assert receipt["retry_at"] == NOW.timestamp() + 3600
    assert "PRIVATE-PROVIDER-KEY" not in repr(store.latest_results())
    restarted = Runner(Store(store.data_dir), Factory(scenario), clock=lambda: NOW + timedelta(seconds=1),
                       adapter_factory=lambda s, t: t)
    restarted.run(execute=False)
    restarted.run(execute=True)
    assert scenario.opens == 1
    assert scenario.submissions == []
    scenario.statuses = [Observation("due", day=DAY)]
    restarted.clock = lambda: NOW + timedelta(seconds=3600)
    assert restarted.run(execute=True)[0].state == "uncertain"
    assert scenario.opens == 2
    assert scenario.submissions == []


@pytest.mark.parametrize("retry_after", [None, 0, -1, True])
def test_pending_rate_limit_without_valid_wait_uses_conservative_read_cooldown(setup, retry_after):
    store, scenario, runner = setup
    assert store.begin_attempt("test", "7", DAY, NOW.timestamp() - 60)
    scenario.statuses = [Observation("rate_limited", day=DAY, retry_after=retry_after)]
    runner.run(execute=True)
    scenario.statuses = [Observation("already", day=DAY)]
    runner.clock = lambda: NOW + timedelta(seconds=599)
    runner.run(execute=True)
    assert scenario.opens == 1
    runner.clock = lambda: NOW + timedelta(seconds=600)
    assert runner.run(execute=True)[0].state == "already"
    assert scenario.opens == 2
    assert scenario.submissions == []


def test_pending_read_cooldown_survives_site_midnight(setup):
    store, scenario, runner = setup
    before_midnight = NOW.replace(hour=15, minute=59, second=50)
    assert store.begin_attempt("test", "7", DAY, before_midnight.timestamp() - 60)
    runner.clock = lambda: before_midnight
    scenario.statuses = [Observation("rate_limited", day=DAY, retry_after=3600)]
    runner.run(execute=True)
    restarted = Runner(Store(store.data_dir), Factory(scenario),
                       clock=lambda: before_midnight + timedelta(seconds=900), adapter_factory=lambda s, t: t)
    restarted.run(execute=False)
    assert scenario.opens == 1
    assert store.receipt("test", "7", "2026-10-31") is None
    assert scenario.submissions == []


@pytest.mark.parametrize(("phase", "as_error"), [
    ("identity", True), ("status", False), ("status", True), ("submit", False), ("submit", True),
    ("solver", True), ("open", True),
])
def test_retry_after_starts_when_result_arrives_not_when_work_begins(setup, phase, as_error):
    store, scenario, runner = setup
    clock = Clock()
    runner.clock = clock
    rate_limit = CheckinError("rate_limited", "SECRET-PROVIDER-KEY", retry_after=3600)

    def delayed(*args, **kwargs):
        clock.advance(30)
        if as_error:
            raise rate_limit
        return Observation("rate_limited", day=DAY, retry_after=3600)

    if phase == "solver":
        store.update_site("test", solver="solverq")
        scenario.challenge = Challenge("https://example.com/profile", "0x-test")

        class Solver:
            solve = staticmethod(delayed)

        runner.solver = Solver()
    elif phase == "open":
        @contextmanager
        def open_site(site):
            delayed()
            yield scenario
        runner.transport_factory.open = open_site
    else:
        setattr(scenario, phase, delayed)
    result = runner.run(execute=True)[0]
    receipt = store.receipt("test", "7", DAY)
    assert receipt["retry_at"] == (NOW + timedelta(seconds=3630)).timestamp()
    assert receipt["updated_at"] == clock.now.timestamp()
    if phase == "submit":
        assert receipt["last_attempt"] == NOW.timestamp()
    assert not store.can_read("test", "7", receipt["retry_at"] - 1)
    assert store.can_read("test", "7", receipt["retry_at"])
    assert result.day == DAY
    assert "SECRET-PROVIDER-KEY" not in repr(result) + repr(store.latest_results())


def test_error_wait_is_anchored_before_slow_browser_cleanup(setup):
    store, scenario, runner = setup
    clock = Clock()
    runner.clock = clock

    def identity():
        clock.advance(30)
        raise CheckinError("rate_limited", "SECRET-PROVIDER-KEY", retry_after=3600)

    @contextmanager
    def open_site(site):
        try:
            yield scenario
        finally:
            clock.advance(20)

    scenario.identity = identity
    runner.transport_factory.open = open_site
    runner.run(execute=True)
    assert clock.now == NOW + timedelta(seconds=50)
    assert store.receipt("test", "7", DAY)["retry_at"] == (NOW + timedelta(seconds=3630)).timestamp()


@pytest.mark.parametrize("as_error", [False, True])
def test_immediate_reconciliation_rate_limit_is_persisted_from_receipt(setup, as_error):
    store, scenario, runner = setup
    clock = Clock()
    runner.clock = clock
    scenario.submission = Observation("uncertain", day=DAY)
    calls = []

    def status(day):
        calls.append(day)
        if len(calls) == 1:
            return Observation("due", day=day)
        clock.advance(30)
        if as_error:
            raise CheckinError("rate_limited", "SECRET-PROVIDER-KEY", retry_after=3600)
        return Observation("rate_limited", day=day, retry_after=3600)

    scenario.status = status
    assert runner.run(execute=True)[0].state == "uncertain"
    receipt = store.receipt("test", "7", DAY)
    assert receipt["retry_at"] == (NOW + timedelta(seconds=3630)).timestamp()
    assert receipt["state"] == "uncertain"
    assert receipt["last_attempt"] == NOW.timestamp()
    clock.advance(1)
    runner.run(execute=True)
    assert calls == [DAY, DAY]
    assert len(scenario.submissions) == 1


def test_unknown_submit_with_retry_after_defers_immediate_reconciliation(setup):
    store, scenario, runner = setup
    clock = Clock()
    runner.clock = clock
    calls = []
    scenario.on_status = lambda: calls.append(DAY)
    scenario.submission = Observation("uncertain", day=DAY, retry_after=3600)
    submit = scenario.submit

    def delayed_submit(*args, **kwargs):
        clock.advance(30)
        return submit(*args, **kwargs)

    scenario.submit = delayed_submit
    assert runner.run(execute=True)[0].state == "uncertain"
    assert calls == [DAY]
    assert store.receipt("test", "7", DAY)["retry_at"] == (NOW + timedelta(seconds=3630)).timestamp()
    assert len(scenario.submissions) == 1


@pytest.mark.parametrize("state", ["success", "rate_limited"])
def test_response_after_site_midnight_keeps_the_original_receipt_day(setup, state):
    store, scenario, runner = setup
    clock = Clock(NOW.replace(hour=15, minute=59, second=50))
    runner.clock = clock

    def submit(day, *, token=None):
        clock.advance(30)
        return Observation(state, day=day, retry_after=3600)

    scenario.submit = submit
    result = runner.run(execute=True)[0]
    assert result.state == state
    assert result.day == DAY
    assert store.receipt("test", "7", "2026-10-31") is None
    assert store.receipt("test", "7", DAY)["retry_at"] == clock.now.timestamp() + 3600


def test_new_day_response_cannot_confirm_previous_day_submission(setup):
    store, scenario, runner = setup
    clock = Clock(NOW.replace(hour=15, minute=59, second=50))
    runner.clock = clock

    def submit(day, *, token=None):
        clock.advance(30)
        return Observation("success", day="2026-10-31", reward=5)

    scenario.submit = submit
    result = runner.run(execute=True)[0]
    assert result.state == "uncertain"
    assert result.day == DAY
    assert store.receipt("test", "7", "2026-10-31") is None
    assert store.receipt("test", "7", DAY)["state"] == "uncertain"


@pytest.mark.parametrize("state", ["success", "already"])
@pytest.mark.parametrize("typed_error", [True, False])
def test_browser_cleanup_cannot_erase_confirmed_receipt_or_reward(setup, state, typed_error):
    store, scenario, runner = setup
    if state == "already":
        scenario.statuses = [Observation("already", day=DAY, reward=5)]

    @contextmanager
    def open_site(site):
        scenario.opens += 1
        yield scenario
        if typed_error:
            raise CheckinError("failed", "PRIVATE-CLEANUP-KEY")
        raise RuntimeError("PRIVATE-CLEANUP-KEY")

    runner.transport_factory.open = open_site
    result = runner.run(execute=True)[0]
    assert result.state == state
    assert result.reward == 5
    assert "browser" in result.message.lower() and "close" in result.message.lower()
    assert "PRIVATE-CLEANUP-KEY" not in repr(result) + repr(store.latest_results())
    receipt = store.receipt("test", "7", DAY)
    assert receipt["state"] == state and receipt["reward"] == 5
    assert runner.run(execute=True)[0].state == "already"
    assert scenario.opens == 1
    assert len(scenario.submissions) == (1 if state == "success" else 0)


@pytest.mark.parametrize("submission", [Observation("uncertain", day=DAY), TimeoutError("SECRET")])
def test_browser_cleanup_keeps_genuinely_unconfirmed_submission_uncertain(setup, submission):
    store, scenario, runner = setup
    scenario.submission = submission

    @contextmanager
    def open_site(site):
        yield scenario
        raise CheckinError("failed", "PRIVATE-CLEANUP-KEY")

    runner.transport_factory.open = open_site
    result = runner.run(execute=True)[0]
    assert result.state == "uncertain"
    assert store.receipt("test", "7", DAY)["state"] == "uncertain"
    assert store.receipt("test", "7", DAY)["reward"] is None
    assert "PRIVATE-CLEANUP-KEY" not in repr(result) + repr(store.latest_results())
    runner.run(execute=True)
    assert len(scenario.submissions) == 1


def test_run_callback_receives_each_completed_site_once_after_persistence(setup):
    store, _, runner = setup
    store.upsert_sites([SiteConfig("second", "Second", "https://second.example", enabled=False)])
    published = []

    def on_result(result):
        if result.site_id == "test":
            assert store.receipt("test", "7", DAY)["state"] == result.state
        published.append(result)

    results = runner.run(["test", "test", "second"], execute=True, on_result=on_result)
    assert published == results
    assert [(result.site_id, result.state) for result in published] == [("test", "success"), ("second", "skipped")]


def test_due_observation_with_retry_after_does_not_start_a_mutation(setup):
    store, scenario, runner = setup
    clock = Clock()
    runner.clock = clock
    scenario.on_status = lambda: clock.advance(30)
    scenario.statuses = [Observation("due", day=DAY, retry_after=3600)]
    assert runner.run(execute=True)[0].state == "rate_limited"
    assert not scenario.submissions
    assert store.receipt("test", "7", DAY)["retry_at"] == (NOW + timedelta(seconds=3630)).timestamp()


@pytest.mark.parametrize("phase", ["identity", "status"])
@pytest.mark.parametrize(("retry_header", "seconds"), [("3600", 3600), ("invalid", 600), (None, 600)])
def test_real_adapter_http_rate_limit_persists_safe_pending_cooldown(setup, phase, retry_header, seconds):
    store, _, _ = setup
    clock = Clock()
    assert store.begin_attempt("test", "7", DAY, NOW.timestamp() - 60)
    calls = []

    class HttpScenario(Scenario):
        def request(self, method, path, *, json_body=None, headers=None):
            calls.append((method, path))
            assert method == "GET"
            if path == "/api/user/self" and phase == "status":
                return HttpResponse(200, {"success": True, "data": {"id": 7}})
            clock.advance(30)
            return HttpResponse(429, {"message": "PRIVATE-PROVIDER-KEY"},
                                headers={"Retry-After": retry_header} if retry_header is not None else {})

    scenario = HttpScenario()
    runner = Runner(store, Factory(scenario), clock=clock)
    result = runner.run(execute=True)[0]
    assert result.state == "rate_limited"
    receipt = store.receipt("test", "7", DAY)
    assert receipt["state"] == "uncertain"
    assert receipt["retry_at"] == clock.now.timestamp() + seconds
    assert "PRIVATE-PROVIDER-KEY" not in repr(result) + repr(store.latest_results())
    calls_before = list(calls)
    clock.advance(1)
    Runner(Store(store.data_dir), Factory(scenario), clock=clock).run(execute=True)
    assert calls == calls_before
    assert scenario.opens == 1


@pytest.fixture
def lottery_setup(tmp_path):
    store = Store(tmp_path)
    store.upsert_sites([SiteConfig("k40", "K40", "https://k40.example", family="sub2api",
                                   user_path="/api/v1/auth/me", checkin_path="/api/v1/check-in",
                                   status_path="/api/v1/check-in/status",
                                   expected_uid="7", lottery="free")])
    scenario = Scenario()
    scenario.statuses = [Observation("already", day=DAY, reward=210)]
    scenario.submission = Observation("success", day=DAY, reward=210)
    runner = Runner(store, Factory(scenario), clock=lambda: NOW,
                    adapter_factory=lambda site, transport: transport)
    return store, scenario, runner


REPORT = {"day": DAY, "mode": "free", "draws": 2, "items": [],
          "cost_free": 176.0, "cost_paid": 0.0, "cost_activity": 0.0,
          "won_free": 30.0, "won_paid": 0.0, "won_activity": 0.0,
          "stopped": "done", "error": None}


def test_a_confirmed_execute_round_follows_with_the_daily_lottery(lottery_setup, monkeypatch):
    store, scenario, runner = lottery_setup
    seen = {}

    def fake_run(site, transport, *, day=None, sleep=None, delay=None):
        seen.update(site=site, transport=transport, day=day)
        return dict(REPORT)

    monkeypatch.setattr(sub2api_lottery, "run", fake_run)
    result = runner.run(execute=True)[0]
    assert result.state == "already"
    assert seen["day"] == DAY and seen["transport"] is scenario
    assert result.lottery == REPORT
    assert store.latest_lotteries()["k40"]["draws"] == 2


def test_the_lottery_never_runs_on_a_dry_round_or_a_disabled_preference(lottery_setup, monkeypatch):
    store, scenario, runner = lottery_setup
    monkeypatch.setattr(sub2api_lottery, "run",
                        lambda *args, **kwargs: pytest.fail("The lottery must not run"))
    assert runner.run()[0].lottery is None
    assert store.latest_lotteries() == {}
    store.update_site("k40", lottery="off")
    assert runner.run(execute=True)[0].lottery is None


def test_a_lottery_failure_keeps_the_checkin_verdict(lottery_setup, monkeypatch):
    store, scenario, runner = lottery_setup
    monkeypatch.setattr(sub2api_lottery, "run",
                        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("draw-boom")))
    result = runner.run(execute=True)[0]
    assert result.state == "already" and result.lottery is None
    assert store.latest_lotteries() == {}
