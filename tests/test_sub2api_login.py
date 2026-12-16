"""Environment-credential pairing for the sub2api password login."""

import pytest

from daily_checkin import sub2api_login


def test_the_env_pair_is_per_site():
    assert sub2api_login.env_prefix("k40") == "DAILY_CHECKIN_K40"
    assert sub2api_login.env_prefix("site-61a317149119") == "DAILY_CHECKIN_SITE_61A317149119"


def test_a_pair_needs_both_values(monkeypatch):
    monkeypatch.setenv("DAILY_CHECKIN_K40_ACCOUNT", "account@example.test")
    monkeypatch.delenv("DAILY_CHECKIN_K40_PASSWORD", raising=False)
    assert sub2api_login.credentials("k40") is None
    assert sub2api_login.configured("k40") is False
    monkeypatch.setenv("DAILY_CHECKIN_K40_PASSWORD", "fixture-password")
    assert sub2api_login.credentials("k40") == ("account@example.test", "fixture-password")
    assert sub2api_login.configured("k40") is True


@pytest.mark.parametrize("account,password", [
    ("", "x"), ("x", ""), ("x" * 257, "y"), ("x", "y" * 257),
    ("a\nb", "y"), ("a", "y\x7f"),
])
def test_malformed_pairs_are_rejected(account, password, monkeypatch):
    monkeypatch.setenv("DAILY_CHECKIN_K40_ACCOUNT", account)
    monkeypatch.setenv("DAILY_CHECKIN_K40_PASSWORD", password)
    assert sub2api_login.credentials("k40") is None
