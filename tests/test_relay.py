import threading

import pytest

from daily_checkin.relay import LoginRelay


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def relay():
    clock = FakeClock()
    opened = []

    def sleep(seconds):
        clock.advance(seconds)

    relay = LoginRelay(launcher=lambda browser, url: opened.append((browser, url)), clock=clock, sleep=sleep)
    return relay, clock, opened


def test_begin_opens_daily_browser_at_helper_page_with_fragment_ticket(relay):
    relay, _, opened = relay
    ticket = relay.begin(
        "https://github.com/login/oauth/authorize?client_id=x&state=abc",
        site_id="test", site_origin="https://example.com", site_login_path="/login")
    assert len(opened) == 1
    browser, url = opened[0]
    assert url.startswith("http://127.0.0.1:8769/browser-login.html#")
    fragment_ticket = url.split("#", 1)[1]
    assert fragment_ticket == ticket
    assert ticket != "" and len(ticket) >= 40


def test_claim_binds_client_and_returns_authorization(relay):
    relay, _, _ = relay
    ticket = relay.begin(
        "https://github.com/login/oauth/authorize?client_id=x&state=abc",
        site_id="test", site_origin="https://example.com", site_login_path="/login")
    result = relay.dispatch("claim", ticket, {"client": "a" * 43, "helper_version": "1.0.0"})
    assert result["authorization_url"].startswith("https://github.com/login/oauth/authorize")
    assert result["expires_in"] > 0
    # A different browser cannot take over the claimed job.
    with pytest.raises(ValueError):
        relay.dispatch("claim", ticket, {"client": "b" * 43, "helper_version": "1.0.0"})


def test_callback_requires_bound_client_and_fires_event(relay):
    relay, _, _ = relay
    ticket = relay.begin(
        "https://github.com/login/oauth/authorize?client_id=x&state=abc",
        site_id="test", site_origin="https://example.com", site_login_path="/login")
    relay.dispatch("claim", ticket, {"client": "a" * 43, "helper_version": "1.0.0"})
    callback = "https://example.com/oauth/github?code=1&state=abc"
    with pytest.raises(ValueError):
        relay.dispatch("callback", ticket, {"client": "b" * 43, "callback": callback})
    relay.dispatch("callback", ticket, {"client": "a" * 43, "callback": callback})
    assert relay.wait(ticket, timeout=0.1) == callback


def test_wait_returns_credentials_for_site_session_mode(relay):
    relay, _, _ = relay
    ticket = relay.begin("https://example.com/login",
                         site_id="test", site_origin="https://example.com", site_login_path="/login",
                         mode="site")
    relay.dispatch("claim", ticket, {"client": "a" * 43, "helper_version": "1.0.0"})
    relay.dispatch("credentials", ticket, {"client": "a" * 43, "credentials": {"uid": "7", "token": "t" * 32}})
    assert relay.wait(ticket, timeout=0.1) == {"uid": "7", "token": "t" * 32}


def test_expired_ticket_is_rejected(relay):
    relay, clock, _ = relay
    ticket = relay.begin(
        "https://github.com/login/oauth/authorize?client_id=x&state=abc",
        site_id="test", site_origin="https://example.com", site_login_path="/login")
    clock.advance(400)
    with pytest.raises(ValueError):
        relay.dispatch("claim", ticket, {"client": "a" * 43, "helper_version": "1.0.0"})


def test_cancel_finishes_job(relay):
    relay, _, _ = relay
    ticket = relay.begin(
        "https://github.com/login/oauth/authorize?client_id=x&state=abc",
        site_id="test", site_origin="https://example.com", site_login_path="/login")
    relay.dispatch("claim", ticket, {"client": "a" * 43, "helper_version": "1.0.0"})
    relay.dispatch("cancel", ticket, {"client": "a" * 43})
    with pytest.raises(ValueError, match="取消"):
        relay.wait(ticket, timeout=0.1)


def test_state_reports_progress(relay):
    relay, _, _ = relay
    ticket = relay.begin(
        "https://github.com/login/oauth/authorize?client_id=x&state=abc",
        site_id="test", site_origin="https://example.com", site_login_path="/login")
    state = relay.dispatch("state", ticket, None)
    assert state["status"] == "waiting_helper"
    assert "message" in state


def test_finish_closes_relay(relay):
    relay, _, _ = relay
    ticket = relay.begin(
        "https://github.com/login/oauth/authorize?client_id=x&state=abc",
        site_id="test", site_origin="https://example.com", site_login_path="/login")
    relay.finish(ticket, True, "done")
    relay.close()
    with pytest.raises(ValueError):
        relay.dispatch("state", ticket, None)


def test_bogus_tickets_and_unknown_actions_are_rejected(relay):
    relay, _, _ = relay
    with pytest.raises(ValueError):
        relay.dispatch("state", "not-a-real-ticket-value!!", None)
    ticket = relay.begin(
        "https://github.com/login/oauth/authorize?client_id=x&state=abc",
        site_id="test", site_origin="https://example.com", site_login_path="/login")
    with pytest.raises(ValueError):
        relay.dispatch("unknown-action", ticket, {})
    with pytest.raises(ValueError):
        relay.dispatch("claim", ticket, {"client": "short", "helper_version": "1.0.0"})


def test_wait_timeout_raises(relay):
    relay, _, _ = relay
    ticket = relay.begin(
        "https://github.com/login/oauth/authorize?client_id=x&state=abc",
        site_id="test", site_origin="https://example.com", site_login_path="/login")
    with pytest.raises(TimeoutError):
        relay.wait(ticket, timeout=0.05)
