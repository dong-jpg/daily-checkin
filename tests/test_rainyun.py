from dataclasses import replace

import pytest

from daily_checkin.catalog import builtin_sites
from daily_checkin.models import CheckinError, Identity
from daily_checkin.rainyun import (
    BADGE_UNSIGNED,
    SIGNED_STATUS_MARK,
    SIGNED_TITLE_MARK,
    RainyunAdapter,
    state_from_page,
)

DAY = "2026-12-10"

SIGNED = {"badge": "已完成", "title": "今日已签到", "status": "已领取"}
UNSIGNED = {"badge": BADGE_UNSIGNED, "title": None, "status": None}
ANONYMOUS = {"badge": None, "title": None, "status": None}


def rainyun_site(**changes):
    site = next(item for item in builtin_sites() if item.id == "rainyun")
    return replace(site, **{"expected_uid": "42", **changes})


class Page:
    """A stand-in for the transport's closed DOM channel."""

    def __init__(self, states, *, click=None, login="logged_in"):
        self.states = list(states)
        self.click_result = {"signed": True} if click is None else click
        self.login_result = login
        self.calls = []

    def open_checkin_page(self):
        self.calls.append("open")

    def read_site_state(self):
        self.calls.append("read")
        assert self.states, "Unexpected additional page read"
        value = self.states.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    def click_checkin(self):
        self.calls.append("click")
        if isinstance(self.click_result, Exception):
            raise self.click_result
        return self.click_result

    def detect_challenge(self):
        return None

    def auto_login(self):
        self.calls.append("login")
        if isinstance(self.login_result, Exception):
            raise self.login_result
        return self.login_result


def test_a_rising_point_balance_confirms_the_check_in():
    adapter = RainyunAdapter(rainyun_site(), Page([UNSIGNED, UNSIGNED], click={"signed": False}))
    balances = iter([2000, 2500])
    adapter._points = lambda: next(balances)
    observation = adapter.submit(DAY)
    assert (observation.state, observation.reward) == ("success", 500)


def test_a_flat_point_balance_stays_uncertain():
    adapter = RainyunAdapter(rainyun_site(), Page([UNSIGNED, UNSIGNED], click={"signed": False}))
    adapter._points = lambda: 2000
    assert adapter.submit(DAY).state == "uncertain"


def test_the_builtin_site_drives_the_earn_page_only():
    site = next(item for item in builtin_sites() if item.id == "rainyun")
    assert (site.family, site.page_path) == ("rainyun", "/account/reward/earn")
    assert site.login_method == "rainyun-auto"
    assert (site.user_path, site.checkin_path, site.status_path) == ("", "", "")


def test_state_from_page_reads_the_reference_markers():
    assert state_from_page(SIGNED)["signed"] is True
    assert state_from_page(UNSIGNED)["signed"] is False
    assert state_from_page({"badge": None, "title": SIGNED_TITLE_MARK, "status": None})["signed"] is True
    assert state_from_page({"badge": None, "title": None, "status": SIGNED_STATUS_MARK})["signed"] is True
    assert state_from_page(ANONYMOUS) == {"authenticated": False, "signed": None,
                                          "badge": None, "title": None, "status": None}


def test_state_from_page_does_not_read_a_binding_prompt_as_a_check_in():
    state = state_from_page({"badge": "需绑定", "title": "签到前需完成绑定",
                             "status": "签到前请先绑定手机号"})
    assert state["authenticated"] is True
    assert state["signed"] is False


def test_state_from_page_rejects_unexpected_values():
    assert state_from_page({"badge": 5, "title": None, "status": None})["authenticated"] is False
    assert state_from_page({"badge": "x" * 201, "title": None, "status": None})["authenticated"] is False
    assert state_from_page("nope")["authenticated"] is False


def test_status_reports_already_from_the_badge():
    assert RainyunAdapter(rainyun_site(), Page([SIGNED])).status(DAY).state == "already"


def test_status_reports_due_when_the_badge_asks_for_a_check_in():
    assert RainyunAdapter(rainyun_site(), Page([UNSIGNED])).status(DAY).state == "due"


def test_status_rejects_an_invalid_day():
    adapter = RainyunAdapter(rainyun_site(), Page([UNSIGNED]))
    with pytest.raises(CheckinError) as error:
        adapter.status("2026-13-01")
    assert error.value.state == "uncertain"


def test_submit_claims_the_reward_only_after_the_page_confirms_it():
    page = Page([UNSIGNED])
    result = RainyunAdapter(rainyun_site(), page).submit(DAY)
    assert (result.state, result.reward, result.reward_unit) == ("success", 500, "points")
    assert page.calls == ["read", "click"]


def test_submit_is_uncertain_when_the_page_never_confirms():
    page = Page([UNSIGNED], click={"signed": False})
    result = RainyunAdapter(rainyun_site(), page).submit(DAY)
    assert result.state == "uncertain"
    assert result.reward is None


def test_submit_reports_needs_verification_when_the_site_refuses_the_challenge():
    # A refused challenge is not a failed check-in: the adapter says so plainly
    # instead of guessing, and the balance shows nothing was claimed.
    page = Page([UNSIGNED], click=CheckinError("needs_verification", "slider"))
    adapter = RainyunAdapter(rainyun_site(), page)
    adapter._points = lambda: 4000
    result = adapter.submit(DAY)
    assert (result.state, result.reward) == ("needs_verification", None)
    assert result.message == "The site demands a human verification step that this tool will not bypass."
    assert page.calls == ["read", "click"]


def test_a_refused_challenge_still_counts_when_the_points_rose():
    page = Page([UNSIGNED], click=CheckinError("needs_verification", "slider"))
    adapter = RainyunAdapter(rainyun_site(), page)
    balances = iter([4000, 4500])
    adapter._points = lambda: next(balances)
    result = adapter.submit(DAY)
    assert (result.state, result.reward) == ("success", 500)


def test_submit_never_clicks_an_already_signed_page():
    page = Page([SIGNED])
    assert RainyunAdapter(rainyun_site(), page).submit(DAY).state == "already"
    assert page.calls == ["read"]


def test_an_expired_session_logs_in_once_and_reopens_the_page():
    page = Page([ANONYMOUS, ANONYMOUS, UNSIGNED], login="logged_in")
    assert RainyunAdapter(rainyun_site(), page).status(DAY).state == "due"
    assert page.calls == ["read", "open", "read", "login", "open", "read"]


def test_an_authenticated_session_is_recognized_after_a_login_redirect(monkeypatch):
    from daily_checkin import rainyun_points

    # The login page redirects an already signed-in browser to the dashboard,
    # which carries none of the earn page's state, so the earn page is opened
    # before the session is judged expired.
    monkeypatch.setattr(rainyun_points, "account_id", lambda: "42")
    page = Page([ANONYMOUS, UNSIGNED])
    assert RainyunAdapter(rainyun_site(), page).identity() == Identity("42")
    assert page.calls == ["read", "open", "read"]


@pytest.mark.parametrize("login", ["needs_verification", CheckinError("needs_verification", "slider")])
def test_a_failed_login_reports_needs_login_without_clicking(login):
    page = Page([ANONYMOUS, ANONYMOUS], login=login)
    with pytest.raises(CheckinError) as error:
        RainyunAdapter(rainyun_site(), page).submit(DAY)
    assert error.value.state == "needs_login"
    assert "click" not in page.calls


def test_a_session_without_credentials_is_not_retried_forever():
    page = Page([ANONYMOUS, ANONYMOUS, ANONYMOUS], login="logged_in")
    with pytest.raises(CheckinError) as error:
        RainyunAdapter(rainyun_site(), page).status(DAY)
    assert error.value.state == "needs_login"
    assert page.calls == ["read", "open", "read", "login", "open", "read"]


def test_identity_needs_an_api_key(monkeypatch):
    from daily_checkin import rainyun_points

    def missing():
        raise rainyun_points.RainyunError("A Rainyun API key is required")

    monkeypatch.setattr(rainyun_points, "account_id", missing)
    with pytest.raises(CheckinError) as error:
        RainyunAdapter(rainyun_site(), Page([UNSIGNED])).identity()
    assert error.value.state == "needs_login"


def test_identity_uses_the_api_account(monkeypatch):
    from daily_checkin import rainyun_points

    monkeypatch.setattr(rainyun_points, "account_id", lambda: "42")
    assert RainyunAdapter(rainyun_site(), Page([UNSIGNED])).identity() == Identity("42")


def test_identity_mismatch_is_refused(monkeypatch):
    from daily_checkin import rainyun_points

    monkeypatch.setattr(rainyun_points, "account_id", lambda: "99")
    with pytest.raises(CheckinError) as error:
        RainyunAdapter(rainyun_site(), Page([UNSIGNED])).identity()
    assert error.value.state == "identity_mismatch"


def test_the_runner_checks_in_end_to_end_without_a_browser(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from datetime import datetime, timezone

    from daily_checkin import rainyun_points
    from daily_checkin.runner import Runner
    from daily_checkin.storage import Store

    monkeypatch.setattr(rainyun_points, "account_id", lambda: "42")
    now = datetime(2026, 12, 10, 2, tzinfo=timezone.utc)
    store = Store(tmp_path)
    store.upsert_sites([rainyun_site()])

    class Factory:
        def __init__(self, page):
            self.page = page

        @contextmanager
        def open(self, site):
            yield self.page

    read_only = Page([UNSIGNED, UNSIGNED])
    results = Runner(store, Factory(read_only), clock=lambda: now).run(["rainyun"], execute=False)
    assert [(item.state, item.reward) for item in results] == [("ready", None)]
    assert "click" not in read_only.calls

    executing = Page([UNSIGNED, UNSIGNED, UNSIGNED])
    results = Runner(store, Factory(executing), clock=lambda: now).run(["rainyun"], execute=True)
    assert [(item.state, item.reward, item.reward_unit) for item in results] == [("success", 500, "points")]
    assert executing.calls == ["read", "read", "read", "click"]


def test_a_read_failure_before_any_click_stays_read_only():
    page = Page([CheckinError("failed", "page closed")])
    with pytest.raises(CheckinError) as error:
        RainyunAdapter(rainyun_site(), page).submit(DAY)
    assert error.value.state == "failed"
    assert "click" not in page.calls
