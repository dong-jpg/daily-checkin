"""RainyunWebClient rides the signed-in page; every fixture is synthetic."""

from datetime import datetime, timezone

import pytest

from daily_checkin.models import CheckinError
from daily_checkin.rainyun_points import RainyunError, plan_renewals
from daily_checkin.rainyun_web import RainyunWebClient


class Transport:
    """A stand-in for the page channel's closed API action."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def rainyun_api(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        assert self.responses, "Unexpected additional API call"
        value = self.responses.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


def ok(data):
    return {"status": 200, "code": 200, "message": None, "data": data}


ACCOUNT = {"Points": 6500}
DETAIL = {"RenewPointPrice": {"7": 2438}, "Data": {"ExpDate": "2026-12-16 19:20:39"}}


def test_points_reads_the_account_through_the_page_session():
    transport = Transport([ok(ACCOUNT)])
    assert RainyunWebClient(transport).points() == 6500
    assert transport.calls == [("GET", "/user/", None)]


def test_instances_and_detail_walk_the_product_paths():
    transport = Transport([ok({"rgs": [81359]}), ok(DETAIL)])
    client = RainyunWebClient(transport)
    assert client.instances("rgs") == [81359]
    assert client.detail("rgs", 81359) is DETAIL
    assert transport.calls == [("GET", "/product/id_list?product_type=rgs", None),
                               ("GET", "/product/rgs/81359/", None)]


def test_instances_accepts_an_empty_product_type():
    transport = Transport([ok({})])
    assert RainyunWebClient(transport).instances("rcs") == []


def test_renew_posts_the_point_renewal_payload():
    transport = Transport([ok("88")])
    result = RainyunWebClient(transport).renew("rgs", 81359, 7)
    assert result == "88"
    assert transport.calls == [("POST", "/product/point_renew",
                               {"duration_day": 7, "product_id": 81359, "product_type": "rgs"})]


def test_a_rejected_request_carries_the_site_message():
    transport = Transport([{"status": 403, "code": 10012,
                            "message": "CSRFToken 验证失败", "data": None}])
    with pytest.raises(RainyunError) as error:
        RainyunWebClient(transport).points()
    assert "CSRFToken" in str(error.value)


def test_a_page_failure_becomes_an_unreachable_report():
    transport = Transport([CheckinError("failed", "The Rainyun API call did not complete")])
    with pytest.raises(RainyunError) as error:
        RainyunWebClient(transport).points()
    assert "could not reach the API" in str(error.value)


def test_plan_renewals_spends_points_through_the_web_session():
    transport = Transport([ok(ACCOUNT), ok({"rgs": [81359]}), ok(DETAIL), ok("88")])
    report = plan_renewals(RainyunWebClient(transport), product_types=["rgs"], execute=True,
                           now=datetime(2026, 12, 15, tzinfo=timezone.utc))
    assert report["points"] == 6500 and report["points_after"] == 4062
    assert report["executed"] == 1 and report["errors"] == 0
    assert report["renewals"][0]["action"] == "renewed"
    assert transport.calls[3] == ("POST", "/product/point_renew",
                                  {"duration_day": 7, "product_id": 81359, "product_type": "rgs"})


def test_plan_renewals_plans_without_spending_through_the_web_session():
    transport = Transport([ok(ACCOUNT), ok({"rgs": [81359]}), ok(DETAIL)])
    report = plan_renewals(RainyunWebClient(transport), product_types=["rgs"], execute=False,
                           now=datetime(2026, 12, 15, tzinfo=timezone.utc))
    assert report["executed"] == 0
    assert report["renewals"][0]["action"] == "planned"
    assert all(call[0] == "GET" for call in transport.calls)
