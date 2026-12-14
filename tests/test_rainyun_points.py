import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from daily_checkin.rainyun_points import (
    PRODUCT_TYPES,
    RainyunClient,
    RainyunError,
    expiry_days,
    plan_renewals,
    renew_price,
)

NOW = datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc)
EXPIRES = {"Data": {"ExpDate": "2026-12-11 12:00:00"}, "RenewPointPrice": {"7": 1500}}


def make_client(routes, *, key="test-key"):
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path, request.content))
        if (request.method, request.url.path) not in routes:
            return httpx.Response(404, json={"code": 404, "message": "not found"})
        return httpx.Response(200, json={"code": 200, "data": routes[(request.method, request.url.path)]})

    return RainyunClient(key, client=httpx.Client(transport=httpx.MockTransport(handler))), calls


def routes(*, points=20000, instances=(11,), detail=EXPIRES):
    table = {
        ("GET", "/user/"): {"ID": 7, "Points": points},
        ("GET", "/product/id_list"): {"rcs": list(instances)},
        ("POST", "/product/point_renew"): {},
    }
    for instance_id in instances:
        table[("GET", f"/product/rcs/{instance_id}/")] = detail
    return table


def test_the_default_plan_covers_every_known_product_type():
    client, calls = make_client(routes())
    report = plan_renewals(client, now=NOW)
    assert tuple(report["product_types"]) == PRODUCT_TYPES
    listed = [path for method, path, _ in calls if path == "/product/id_list"]
    assert len(listed) == len(PRODUCT_TYPES)


def test_one_failed_product_type_is_skipped_not_fatal():
    def handler(request):
        if request.url.path == "/user/":
            return httpx.Response(200, json={"code": 200, "data": {"ID": 7, "Points": 20000}})
        if request.url.path == "/product/id_list":
            if request.url.params.get("product_type") == "broken":
                return httpx.Response(200, json={"code": 400, "message": "unknown type"})
            return httpx.Response(200, json={"code": 200, "data": {"rcs": [11]}})
        return httpx.Response(200, json={"code": 200, "data": EXPIRES})

    client = RainyunClient("test-key", client=httpx.Client(transport=httpx.MockTransport(handler)))
    report = plan_renewals(client, product_types=("rcs", "broken"), execute=True, now=NOW)
    assert report["executed"] == 1
    assert report["errors"] == 0
    assert report["renewals"][0]["action"] == "renewed"
    assert report["renewals"][1]["action"] == "skipped"
    assert "unknown type" in report["renewals"][1]["reason"]


def test_a_dry_run_reports_the_plan_without_spending_points():
    client, calls = make_client(routes())
    report = plan_renewals(client, product_types=("rcs",), now=NOW)
    assert report["renewals"][0]["action"] == "planned"
    assert report["renewals"][0]["points_cost"] == 1500
    assert (report["points"], report["points_after"], report["executed"]) == (20000, 18500, 0)
    assert all(method != "POST" for method, _, _ in calls)


def test_execute_sends_exactly_the_reference_body():
    client, calls = make_client(routes())
    report = plan_renewals(client, product_types=("rcs",), execute=True, now=NOW)
    assert report["executed"] == 1
    posts = [call for call in calls if call[0] == "POST"]
    assert len(posts) == 1
    assert json.loads(posts[0][2]) == {"duration_day": 7, "product_id": 11, "product_type": "rcs"}


def test_the_reserve_blocks_a_renewal():
    client, calls = make_client(routes(points=6000))
    report = plan_renewals(client, product_types=("rcs",), execute=True, now=NOW)
    assert report["renewals"][0]["action"] == "skipped"
    assert "reserve" in report["renewals"][0]["reason"]
    assert all(method != "POST" for method, _, _ in calls)


def test_a_blacklisted_instance_is_skipped():
    client, calls = make_client(routes())
    report = plan_renewals(client, product_types=("rcs",), blacklist=["11"], execute=True, now=NOW)
    assert report["renewals"][0]["action"] == "skipped"
    assert "blacklist" in report["renewals"][0]["reason"]
    assert all(method != "POST" for method, _, _ in calls)


def test_an_unpriced_renewal_is_skipped():
    client, _ = make_client(routes(detail={"Data": {"ExpDate": "2026-12-11 12:00:00"}, "RenewPointPrice": {}}))
    report = plan_renewals(client, product_types=("rcs",), execute=True, now=NOW)
    assert report["renewals"][0]["action"] == "skipped"
    assert "7-day point price" in report["renewals"][0]["reason"]


def test_an_instance_that_expires_later_is_skipped():
    detail = {"Data": {"ExpDate": "2026-12-20 12:00:00"}, "RenewPointPrice": {"7": 1500}}
    client, calls = make_client(routes(detail=detail))
    report = plan_renewals(client, product_types=("rcs",), execute=True, now=NOW)
    assert report["renewals"][0]["days_left"] == 10
    assert report["renewals"][0]["action"] == "skipped"
    assert all(method != "POST" for method, _, _ in calls)


def test_an_unreadable_expiry_is_skipped():
    client, calls = make_client(routes(detail={"Data": {}, "RenewPointPrice": {"7": 1500}}))
    report = plan_renewals(client, product_types=("rcs",), execute=True, now=NOW)
    assert report["renewals"][0]["days_left"] is None
    assert "expiry" in report["renewals"][0]["reason"]
    assert all(method != "POST" for method, _, _ in calls)


def test_the_renewal_limit_caps_one_run():
    client, calls = make_client(routes(instances=(11, 12, 13), points=200000))
    report = plan_renewals(client, product_types=("rcs",), execute=True, max_renewals=2, now=NOW)
    assert report["executed"] == 2
    assert report["renewals"][2]["action"] == "skipped"
    assert "limit" in report["renewals"][2]["reason"]
    assert len([call for call in calls if call[0] == "POST"]) == 2


def test_an_account_owning_no_instances_reports_an_empty_plan():
    client, calls = make_client({("GET", "/user/"): {"ID": 7, "Points": 2000},
                                 ("GET", "/product/id_list"): {}})
    assert client.instances("rcs") == []
    report = plan_renewals(client, product_types=("rcs",), now=NOW)
    assert report["renewals"] == []
    assert report["points"] == 2000
    assert all(method != "POST" for method, _, _ in calls)


def test_a_failed_renewal_is_counted_and_does_not_claim_success():
    table = routes()
    def handler(request):
        if request.method == "POST":
            return httpx.Response(200, json={"code": 500, "message": "no points"})
        return httpx.Response(200, json={"code": 200, "data": table[(request.method, request.url.path)]})

    client = RainyunClient("test-key", client=httpx.Client(transport=httpx.MockTransport(handler)))
    report = plan_renewals(client, product_types=("rcs",), execute=True, now=NOW)
    assert report["renewals"][0]["action"] == "skipped"
    assert report["executed"] == 0
    assert report["errors"] == 1


def test_account_id_reads_the_profile():
    client, _ = make_client({("GET", "/user/"): {"ID": 7, "Points": 100}})
    assert client.account_id() == "7"


def test_account_id_rejects_a_profile_without_identity():
    client, _ = make_client({("GET", "/user/"): {"Points": 100}})
    with pytest.raises(RainyunError):
        client.account_id()


def test_a_missing_key_is_refused():
    with pytest.raises(RainyunError):
        RainyunClient("")


def test_api_errors_never_echo_the_key():
    def handler(request):
        return httpx.Response(200, json={"code": 401, "message": "unauthorized"})

    client = RainyunClient("super-secret-key", client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(RainyunError) as error:
        client.points()
    assert "super-secret-key" not in str(error.value)


def test_expiry_days_reads_every_supported_shape():
    moment = NOW + timedelta(days=4)
    assert expiry_days(int(moment.timestamp()), NOW) == 4
    assert expiry_days(int(moment.timestamp() * 1000), NOW) == 4
    assert expiry_days(moment.strftime("%Y-%m-%d %H:%M:%S"), NOW) == 4
    assert expiry_days("not a date", NOW) is None
    assert expiry_days(None, NOW) is None


def test_renew_price_requires_the_exact_day_count():
    assert renew_price({"RenewPointPrice": {"7": 1500}}, 7) == 1500
    assert renew_price({"RenewPointPrice": {"7": "1500"}}, 7) is None
    assert renew_price({"RenewPointPrice": {}}, 7) is None
    assert renew_price({}, 7) is None


def test_invalid_options_are_refused_before_any_request():
    client, calls = make_client(routes())
    for changes in ({"days": 0}, {"days": 31}, {"threshold_days": -1}, {"max_renewals": 0}):
        with pytest.raises(RainyunError):
            plan_renewals(client, **{"product_types": ("rcs",), **changes})
    assert calls == []
