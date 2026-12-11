from collections import deque
from dataclasses import replace

import pytest

from daily_checkin.catalog import builtin_sites
from daily_checkin.models import CheckinError, HttpResponse, Identity

DAY = "2026-12-10"


def altare_site(**changes):
    site = next(item for item in builtin_sites() if item.id == "altare")
    return replace(site, **{"expected_uid": "1001", **changes})


class Transport:
    def __init__(self, *responses):
        self.responses = deque(responses)
        self.calls = []

    def request(self, method, path, *, json_body=None, headers=None):
        self.calls.append((method, path, json_body))
        assert self.responses, "Unexpected additional request"
        response = self.responses.popleft()
        if isinstance(response, Exception):
            raise response
        return response


def reply(data, *, status=200):
    return HttpResponse(status, data, "application/json", {})


def teams(*rows):
    return reply({"items": [{"id": tenant, "role": role} for tenant, role in rows]})


def daily(can_claim, **fields):
    return reply({"daily": {"canClaim": can_claim, **fields}})


def adapter_for(*responses, **changes):
    from daily_checkin.altare import AltareAdapter

    transport = Transport(*responses)
    adapter = AltareAdapter(altare_site(**changes), transport)
    adapter._current_day = lambda: DAY
    return adapter, transport


def test_identity_reads_the_console_user():
    adapter, transport = adapter_for(reply({"user": {"id": 1001, "emailVerified": True}}))
    assert adapter.identity() == Identity("1001")
    assert transport.calls == [("GET", "/api/user/me", None)]


def test_identity_requires_the_user_object():
    adapter, _ = adapter_for(reply({"id": 1001}))
    with pytest.raises(CheckinError) as error:
        adapter.identity()
    assert error.value.state == "uncertain"


def test_identity_reports_an_unauthenticated_session():
    adapter, _ = adapter_for(reply({"message": "Unauthorized"}, status=401))
    with pytest.raises(CheckinError) as error:
        adapter.identity()
    assert error.value.state == "needs_login"


def test_identity_stops_at_an_unverified_email():
    adapter, _ = adapter_for(reply({"user": {"id": 1001, "emailVerified": False}}))
    with pytest.raises(CheckinError) as error:
        adapter.identity()
    assert error.value.state == "needs_verification"


def test_identity_never_binds_a_different_account():
    adapter, _ = adapter_for(reply({"user": {"id": 1002}}))
    with pytest.raises(CheckinError) as error:
        adapter.identity()
    assert error.value.state == "identity_mismatch"


def test_status_is_due_when_an_owned_team_can_claim():
    adapter, transport = adapter_for(teams(("t1", "owner")), daily(True, currentStreak=3))
    assert adapter.status(DAY).state == "due"
    assert transport.calls == [("GET", "/api/tenants", None), ("GET", "/api/tenants/t1/rewards", None)]


def test_status_is_already_when_every_owned_team_reports_claimed():
    adapter, _ = adapter_for(teams(("t1", "owner"), ("t2", "owner")), daily(False), daily(False))
    assert adapter.status(DAY).state == "already"


def test_status_ignores_a_team_the_account_does_not_own():
    adapter, transport = adapter_for(teams(("t1", "member")))
    assert adapter.status(DAY).state == "unsupported"
    assert transport.calls == [("GET", "/api/tenants", None)]


def test_status_is_uncertain_without_a_boolean_claim_flag():
    adapter, _ = adapter_for(teams(("t1", "owner")), reply({"daily": {"canClaim": "yes"}}))
    assert adapter.status(DAY).state == "uncertain"


def test_status_is_uncertain_for_a_malformed_team_row():
    adapter, transport = adapter_for(reply({"items": [{"id": "bad!id", "role": "owner"}]}))
    assert adapter.status(DAY).state == "uncertain"
    assert transport.calls == [("GET", "/api/tenants", None)]


def test_submit_claims_once_and_needs_the_status_receipt():
    adapter, transport = adapter_for(
        teams(("t1", "owner")), daily(True),
        reply({"totalRewardCents": 167, "baseRewardCents": 100, "streakBonusCents": 67}),
        teams(("t1", "owner")), daily(False, currentStreak=4),
    )
    observation = adapter.submit(DAY)
    assert (observation.state, observation.reward, observation.reward_unit) == ("success", 167, "cents")
    assert transport.calls[2] == ("POST", "/api/tenants/t1/rewards/claim", {})


def test_submit_stays_uncertain_when_the_site_still_offers_a_claim():
    adapter, _ = adapter_for(
        teams(("t1", "owner")), daily(True),
        reply({"totalRewardCents": 167}),
        teams(("t1", "owner")), daily(True),
    )
    observation = adapter.submit(DAY)
    assert (observation.state, observation.reward) == ("uncertain", None)


def test_a_conflicting_claim_is_reconciled_into_already():
    adapter, _ = adapter_for(
        teams(("t1", "owner")), daily(True),
        reply({"message": "Already claimed"}, status=409),
        teams(("t1", "owner")), daily(False),
    )
    assert adapter.submit(DAY).state == "already"


def test_submit_never_posts_when_status_is_not_due():
    adapter, transport = adapter_for(teams(("t1", "owner")), daily(False))
    assert adapter.submit(DAY).state == "already"
    assert [call[0] for call in transport.calls] == ["GET", "GET"]


def test_submit_rejects_a_solver_token():
    adapter, transport = adapter_for()
    assert adapter.submit(DAY, token="x" * 32).state == "unsupported"
    assert transport.calls == []


def test_tenant_path_requires_one_valid_placeholder():
    from daily_checkin.altare import tenant_path

    assert tenant_path("/api/tenants/{tenant}/rewards", "t1") == "/api/tenants/t1/rewards"
    with pytest.raises(CheckinError):
        tenant_path("/api/tenants/{tenant}/rewards/{tenant}", "t1")
    with pytest.raises(CheckinError):
        tenant_path("/api/tenants/{tenant}/rewards", "t1/claim")


def test_the_builtin_site_is_a_utc_team_scoped_route():
    site = altare_site()
    assert (site.family, site.timezone, site.timezone_verified) == ("altare", "UTC", True)
    assert site.page_path == "/billing/rewards/daily"
    assert site.status_path == "/api/tenants/{tenant}/rewards"
    assert site.checkin_path == "/api/tenants/{tenant}/rewards/claim"


class Page:
    def add_init_script(self, script):
        pass

    def route(self, pattern, handler):
        pass

    def on(self, event, handler):
        pass


def browser_transport():
    from daily_checkin.browser import BrowserTransport

    return BrowserTransport(altare_site(), Page())


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/user/me"),
    ("GET", "/api/tenants"),
    ("GET", "/api/tenants/t1/rewards"),
    ("POST", "/api/tenants/t1/rewards/claim"),
])
def test_the_browser_registers_only_the_team_scoped_routes(method, path):
    browser_transport()._validate_request(method, path)


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/tenants/t1/rewards/claim"),
    ("POST", "/api/tenants/t1/rewards"),
    ("POST", "/api/tenants/bad!id/rewards/claim"),
    ("GET", "/api/tenants/t1/rewards?x=1"),
    ("DELETE", "/api/tenants/t1/rewards"),
    ("GET", "/api/tenants/../rewards"),
])
def test_the_browser_rejects_unregistered_altare_routes(method, path):
    with pytest.raises(ValueError):
        browser_transport()._validate_request(method, path)


def test_one_unreadable_team_does_not_hide_another_teams_claim():
    adapter, transport = adapter_for(
        teams(("t1", "owner"), ("t2", "owner")),
        reply({"message": "forbidden"}, status=403),
        daily(True),
    )
    assert adapter.status(DAY).state == "due"
    assert transport.calls == [
        ("GET", "/api/tenants", None),
        ("GET", "/api/tenants/t1/rewards", None),
        ("GET", "/api/tenants/t2/rewards", None),
    ]


def test_an_unreadable_team_prevents_an_already_verdict():
    adapter, _ = adapter_for(
        teams(("t1", "owner"), ("t2", "owner")),
        daily(False),
        reply({"message": "boom"}, status=500),
    )
    assert adapter.status(DAY).state == "uncertain"


def test_the_team_cap_counts_only_owned_teams():
    rows = [(f"m{index}", "member") for index in range(21)] + [("t1", "owner")]
    adapter, _ = adapter_for(teams(*rows), daily(True))
    assert adapter.status(DAY).state == "due"


def test_a_member_row_with_an_unexpected_id_does_not_block_the_owned_team():
    adapter, _ = adapter_for(
        reply({"items": [{"id": "acme.io", "role": "member"}, {"id": "t1", "role": "owner"}]}),
        daily(True),
    )
    assert adapter.status(DAY).state == "due"


def test_reward_cents_reads_the_nested_daily_envelope():
    from daily_checkin.altare import reward_cents

    assert reward_cents({"daily": {"totalRewardCents": 167}}) == 167
    assert reward_cents({"data": {"daily": {"totalRewardCents": 167}}}) == 167
    assert reward_cents({"totalRewardCents": True}) is None
    assert reward_cents({"totalRewardCents": -1}) is None
    assert reward_cents({}) is None


def test_daily_object_accepts_the_data_envelope():
    from daily_checkin.altare import daily_object

    assert daily_object({"data": {"daily": {"canClaim": True}}}) == {"canClaim": True}
    assert daily_object({"data": {"canClaim": False}}) == {"canClaim": False}
    assert daily_object({"data": {}}) is None


def test_a_run_that_drifts_past_midnight_claims_nothing():
    adapter, transport = adapter_for(teams(("t1", "owner")), daily(True))
    adapter._current_day = lambda: "2026-12-11"
    assert adapter.submit(DAY).state == "uncertain"
    assert [call[0] for call in transport.calls] == ["GET", "GET"]


def test_a_claim_that_lands_on_the_next_day_is_not_a_success():
    adapter, transport = adapter_for(
        teams(("t1", "owner")), daily(True), reply({"totalRewardCents": 167}))
    days = iter([DAY, "2026-12-11", "2026-12-11"])
    adapter._current_day = lambda: next(days)
    assert adapter.submit(DAY).state == "uncertain"
    assert transport.calls[-1][0] == "POST"


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/tenants/{tenant}/rewards"),
    ("POST", "/api/tenants/{tenant}/rewards/claim"),
])
def test_the_unexpanded_template_is_not_a_registered_route(method, path):
    with pytest.raises(ValueError):
        browser_transport()._validate_request(method, path)


def test_the_browser_login_allowlist_is_altare_only():
    from daily_checkin.browser import BrowserTransport

    other = next(item for item in builtin_sites() if item.id == "anyrouter")
    transport = BrowserTransport(other, Page())
    assert "/api/auth/login" not in transport._login_post_paths
    assert "/api/v1/auth/login" in transport._login_post_paths
    assert "/api/auth/login" in browser_transport()._login_post_paths

