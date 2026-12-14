import pytest

from daily_checkin import rainyun_cap
from daily_checkin.catalog import builtin_sites
from daily_checkin.models import CheckinError
from daily_checkin.rainyun_cap import CapBrowser

EARN = "https://app.rainyun.com/account/reward/earn"


def rainyun_site():
    return next(item for item in builtin_sites() if item.id == "rainyun")


def signed():
    return {"badge": "已完成", "title": "今日已签到", "status": "已领取"}


def unsigned():
    return {"badge": "去签到", "title": "选择今日奖励", "status": "每天可任选一种奖励"}


class Driver:
    """A stand-in for one ChromeDriver session.

    Each script the browser runs is recognised by an anchor unique to it, so a
    test scripts the page's answers instead of replaying call order.
    """

    def __init__(self, *, snapshot=None, cap_click=None, cap_state=None, reward=None, log=None,
                 failure=None, failure_after=0, url=EARN):
        self.snapshot = list(snapshot or [])
        self.cap_click = list(cap_click or [])
        self.cap_state = list(cap_state or [])
        self.reward = list(reward or [])
        self.log = list(log or [])
        self.failure = failure
        self.failure_after = failure_after
        self.url = url
        self.visited = []
        self.scripts = []

    def execute_script(self, script, *arguments):
        if self.failure is not None and len(self.scripts) >= self.failure_after:
            raise self.failure
        self.scripts.append(script)
        if "badge: text(" in script:
            return self.snapshot.pop(0) if self.snapshot else unsigned()
        if "daily-check-in__reward" in script:
            return self.reward.pop(0) if self.reward else True
        if "captcha-trigger" in script:
            return self.cap_click.pop(0) if self.cap_click else "absent"
        if "data-state" in script:
            return self.cap_state.pop(0) if self.cap_state else "done"
        if "arguments[4]" in script:
            return True
        return True

    def get_log(self, name):
        return list(self.log)

    def get(self, url):
        self.visited.append(url)

    @property
    def current_url(self):
        return self.url

    def find_elements(self, by, value):
        return []

    def quit(self):
        self.visited.append("quit")

    def execute_cdp_cmd(self, name, payload):
        self.scripts.append(name)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    for name in ("STATE_TIMEOUT", "REWARD_TIMEOUT", "MOUNT_TIMEOUT", "CAP_TIMEOUT", "SIGNED_TIMEOUT"):
        monkeypatch.setattr(rainyun_cap, name, 0.0)
    monkeypatch.setattr(rainyun_cap, "POLL", 0.0)


def test_the_channel_is_opt_in(monkeypatch):
    monkeypatch.delenv(rainyun_cap.BACKEND_ENV, raising=False)
    assert rainyun_cap.selected() is False
    monkeypatch.setenv(rainyun_cap.BACKEND_ENV, " SELENIUM ")
    assert rainyun_cap.selected() is True
    monkeypatch.setenv(rainyun_cap.BACKEND_ENV, "playwright")
    assert rainyun_cap.selected() is False


def test_the_sandbox_stays_on_unless_the_opt_out_is_explicit(monkeypatch, tmp_path):
    pytest.importorskip("selenium")
    from selenium import webdriver

    captured = {}

    class FakeService:
        def __init__(self, *, executable_path=None):
            pass

    class StartedDriver(Driver):
        def set_script_timeout(self, value):
            pass

    def fake_chrome(*, service=None, options=None):
        captured[options] = list(options.arguments)
        return StartedDriver()

    monkeypatch.setattr(rainyun_cap, "driver_path", lambda: "/usr/bin/chromedriver")
    monkeypatch.setattr(rainyun_cap, "browser_binary", lambda: "/usr/bin/chromium")
    monkeypatch.setattr(webdriver, "Chrome", fake_chrome)
    monkeypatch.setattr(webdriver.chrome.service, "Service", FakeService)

    monkeypatch.setenv("DAILY_CHECKIN_BROWSER_NO_SANDBOX", "")
    CapBrowser(rainyun_site(), tmp_path / "p1").start()
    monkeypatch.setenv("DAILY_CHECKIN_BROWSER_NO_SANDBOX", "1")
    CapBrowser(rainyun_site(), tmp_path / "p2").start()
    for options, arguments in captured.items():
        if "--user-data-dir=%s" % (tmp_path / "p1") in arguments:
            assert "--no-sandbox" not in arguments
        else:
            assert "--no-sandbox" in arguments


def test_the_window_has_to_fit_the_screen():
    assert rainyun_cap.fits((1920, 1080)) is True
    assert rainyun_cap.fits(rainyun_cap.WINDOW) is True
    assert rainyun_cap.fits((822, 600)) is False
    assert rainyun_cap.fits(None) is False


def test_the_desktop_size_is_read_from_the_display(monkeypatch):
    monkeypatch.setattr(rainyun_cap.shutil, "which", lambda name: "/usr/bin/" + name)
    completed = type("Completed", (), {"stdout": "  dimensions:    822x600 pixels (0,0)"})()
    monkeypatch.setattr(rainyun_cap.subprocess, "run", lambda *a, **k: completed)
    assert rainyun_cap.screen_size(":1") == (822, 600)
    assert rainyun_cap.screen_size(None) is None


def test_an_unreadable_display_is_not_guessed(monkeypatch):
    monkeypatch.setattr(rainyun_cap.shutil, "which", lambda name: None)
    assert rainyun_cap.screen_size(":1") is None


def test_a_signed_page_needs_no_click():
    driver = Driver(snapshot=[signed()])
    assert CapBrowser(rainyun_site(), "profile", driver=driver).click_checkin() == {"signed": True}
    assert not driver.visited


def test_an_unauthenticated_page_asks_for_a_login():
    driver = Driver(snapshot=[{"badge": None, "title": None, "status": None}])
    with pytest.raises(CheckinError) as caught:
        CapBrowser(rainyun_site(), "profile", driver=driver).click_checkin()
    assert caught.value.state == "needs_login"


def test_a_prerequisite_badge_is_not_clicked_through():
    driver = Driver(snapshot=[{"badge": "未实名", "title": None, "status": None}])
    with pytest.raises(CheckinError) as caught:
        CapBrowser(rainyun_site(), "profile", driver=driver).click_checkin()
    assert caught.value.state == "unsupported"


def test_a_completed_widget_and_signed_badge_report_success():
    driver = Driver(snapshot=[unsigned(), signed()], cap_click=["clicked"], cap_state=["done"])
    assert CapBrowser(rainyun_site(), "profile", driver=driver).click_checkin() == {"signed": True}


def test_a_missing_widget_is_not_a_verification_failure():
    driver = Driver(snapshot=[unsigned(), unsigned()], cap_click=["absent"])
    assert CapBrowser(rainyun_site(), "profile", driver=driver).click_checkin() == {"signed": False}


def test_a_widget_error_is_reported_as_unfinished_verification():
    driver = Driver(snapshot=[unsigned()], cap_click=["clicked"], cap_state=["error"])
    with pytest.raises(CheckinError) as caught:
        CapBrowser(rainyun_site(), "profile", driver=driver).click_checkin()
    assert caught.value.state == "needs_verification"
    assert "did not complete" in caught.value.message


def test_a_console_refusal_stops_the_claim_immediately():
    refusal = {"level": "SEVERE", "message": "cap solve [instr_blocked] automated_browser"}
    driver = Driver(snapshot=[unsigned()], cap_click=["pending"], log=[refusal])
    with pytest.raises(CheckinError) as caught:
        CapBrowser(rainyun_site(), "profile", driver=driver).click_checkin()
    assert caught.value.state == "needs_verification"
    assert "refused" in caught.value.message


def test_a_refusal_during_the_signed_wait_is_reported():
    refusal = {"level": "SEVERE", "message": "cap solve [invalid_solution] Blocked by instrumentation"}
    driver = Driver(snapshot=[unsigned(), unsigned()], cap_click=["clicked"], cap_state=["done"],
                    log=[refusal])
    with pytest.raises(CheckinError) as caught:
        CapBrowser(rainyun_site(), "profile", driver=driver).click_checkin()
    assert caught.value.state == "needs_verification"


def test_a_missing_reward_choice_is_reported():
    driver = Driver(snapshot=[unsigned()], reward=[False])
    with pytest.raises(CheckinError) as caught:
        CapBrowser(rainyun_site(), "profile", driver=driver).click_checkin()
    assert caught.value.state == "needs_verification"
    assert "reward" in caught.value.message


def test_a_broken_page_is_reported_with_the_requested_evidence_state():
    driver = Driver(failure=RuntimeError("driver is gone"))
    with pytest.raises(CheckinError) as caught:
        CapBrowser(rainyun_site(), "profile", driver=driver).read_site_state()
    assert caught.value.state == "failed"


def test_an_unreadable_page_mid_claim_is_ambiguous_not_failed():
    driver = Driver(snapshot=[unsigned(), unsigned()], failure=RuntimeError("driver is gone"),
                    failure_after=1)
    with pytest.raises(CheckinError) as caught:
        CapBrowser(rainyun_site(), "profile", driver=driver).click_checkin()
    assert caught.value.state == "uncertain"


def test_marker_cleanup_failing_is_not_fatal():
    class WithoutCdp(Driver):
        def execute_cdp_cmd(self, name, payload):
            raise RuntimeError("no cdp")

    browser = CapBrowser(rainyun_site(), "profile", driver=WithoutCdp())
    browser._clean_markers()


def test_the_check_in_page_is_the_configured_one():
    driver = Driver()
    CapBrowser(rainyun_site(), "profile", driver=driver).open_checkin_page()
    assert driver.visited == [EARN]


def test_the_earn_page_has_no_turnstile_metadata():
    assert CapBrowser(rainyun_site(), "profile", driver=Driver()).detect_challenge() is None


def test_a_closed_browser_is_not_read():
    browser = CapBrowser(rainyun_site(), "profile")
    with pytest.raises(CheckinError) as caught:
        browser.read_site_state()
    assert caught.value.state == "failed"


def test_closing_releases_the_session():
    driver = Driver()
    browser = CapBrowser(rainyun_site(), "profile", driver=driver)
    assert browser.close() is True
    assert driver.visited == ["quit"]
    assert browser.close() is True
