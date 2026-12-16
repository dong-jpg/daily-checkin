from collections import deque
from dataclasses import replace
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from daily_checkin.catalog import builtin_sites
from daily_checkin.models import CheckinError, HttpResponse, SiteConfig

DAY = "2026-10-30"
FAMILIES = ("newapi", "anyrouter", "sub2api", "sidrune", "welfare", "agentrouter")


class Transport:
    def __init__(self, *responses):
        self.responses = deque(responses)
        self.calls = []

    def request(self, method, path, *, json_body=None, headers=None):
        self.calls.append((method, path, json_body, headers))
        assert self.responses, "Unexpected additional request"
        response = self.responses.popleft()
        if isinstance(response, Exception):
            raise response
        return response

    def fresh_login(self, login_method):
        self.calls.append(("LOGIN", login_method, None, None))
        assert self.responses, "Unexpected additional login"
        response = self.responses.popleft()
        if isinstance(response, Exception):
            raise response
        return response

    def detect_challenge(self):
        return None


def site_for(family="newapi", **changes):
    template = next((site for site in builtin_sites() if site.family == family), None)
    template = template or SiteConfig("sample", "Sample", "https://site.example.test", family=family)
    return replace(template, **{
        "id": "fixture-site", "name": "Synthetic site", "origin": "https://site.example.test",
        "expected_uid": "42", **changes,
    })


def adapter_for(family="newapi", *responses, **changes):
    from daily_checkin.adapters import SiteAdapter

    transport = Transport(*responses)
    adapter = SiteAdapter(site_for(family, **changes), transport)
    adapter._current_day = lambda: DAY
    return adapter, transport


def reply(data, *, status=200, content_type="application/json", headers=None):
    return HttpResponse(status, data, content_type, headers or {})


def newapi_status(checked, records=None, **data):
    return reply({"success": True, "data": {
        "enabled": True, "stats": {"checked_in_today": checked, "records": records or []}, **data,
    }})


def log_reply(*items, **data):
    return reply({"success": True, "data": {"items": list(items), "total": len(items), **data}})


def checkin_log(day=DAY, **changes):
    stamp = datetime.fromisoformat(day + "T06:00:00+08:00").timestamp()
    return {"type": 4, "content": "\u6bcf\u65e5\u7b7e\u5230\u6210\u529f", "created_at": stamp,
            "user_id": 42, **changes}


@pytest.mark.parametrize("family", FAMILIES)
def test_html_success_is_not_a_receipt(family):
    adapter, _ = adapter_for(family)
    result = adapter.interpret_submit(reply("<p>success</p>", content_type="text/html"), DAY)
    assert result.state == "uncertain"
    assert result.reward is None


@pytest.mark.parametrize("family", FAMILIES)
def test_generic_success_is_not_a_receipt(family):
    adapter, _ = adapter_for(family)
    result = adapter.interpret_submit(reply({"success": True, "code": 0, "message": "success"}), DAY)
    assert result.state == "uncertain"


@pytest.mark.parametrize("family", FAMILIES)
def test_identity_uses_only_the_family_identity_schema(family):
    data = {"user": {"id": 42}} if family == "welfare" else {"id": 42}
    body = {"code": 0, "data": data} if family in {"sub2api", "sidrune"} else {
        "success": True, "data": data,
    }
    adapter, transport = adapter_for(family, reply(body))
    assert adapter.identity().uid == "42"
    assert transport.calls[0][0] == "GET"
    assert urlsplit(transport.calls[0][1]).path == adapter.site.user_path


@pytest.mark.parametrize("uid", [True, False, 0, -1, 1.5, "", " 42 ", "a?token=secret"])
def test_identity_rejects_invalid_uid(uid):
    adapter, _ = adapter_for("newapi", reply({"success": True, "data": {"id": uid}}))
    with pytest.raises(CheckinError) as error:
        adapter.identity()
    assert error.value.state in {"needs_login", "uncertain"}


def test_identity_mismatch_is_distinct_and_does_not_expose_the_user():
    adapter, _ = adapter_for("newapi", reply({"success": True, "data": {
        "id": 43, "access_token": "fixture-secret-token", "email": "private@example.test",
    }}))
    with pytest.raises(CheckinError) as error:
        adapter.identity()
    assert error.value.state == "identity_mismatch"
    assert "43" not in str(error.value)


class AutoLoginTransport(Transport):
    """A sub2api transport whose session comes back after one credential login."""

    def __init__(self, *responses, outcome="logged_in"):
        super().__init__(*responses)
        self.logins = 0
        self.outcome = outcome

    def sub2api_auto_login(self):
        self.logins += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def sub2api_adapter(transport, **changes):
    from daily_checkin.adapters import SiteAdapter

    adapter = SiteAdapter(site_for("sub2api", **changes), transport)
    adapter._current_day = lambda: DAY
    return adapter


def test_identity_recovers_an_expired_session_with_one_auto_login(monkeypatch):
    monkeypatch.setenv("DAILY_CHECKIN_FIXTURE_SITE_ACCOUNT", "account@example.test")
    monkeypatch.setenv("DAILY_CHECKIN_FIXTURE_SITE_PASSWORD", "fixture-password")
    transport = AutoLoginTransport(
        reply({"code": 401, "message": "unauthorized"}, status=401),
        reply({"code": 0, "data": {"id": 42}}))
    adapter = sub2api_adapter(transport, login_method="sub2api-auto")
    assert adapter.identity().uid == "42"
    assert transport.logins == 1


def test_identity_does_not_auto_login_without_the_opt_in(monkeypatch):
    monkeypatch.setenv("DAILY_CHECKIN_FIXTURE_SITE_ACCOUNT", "account@example.test")
    monkeypatch.setenv("DAILY_CHECKIN_FIXTURE_SITE_PASSWORD", "fixture-password")
    transport = AutoLoginTransport(reply({"code": 401, "message": "unauthorized"}, status=401))
    adapter = sub2api_adapter(transport, login_method="manual")
    with pytest.raises(CheckinError) as error:
        adapter.identity()
    assert error.value.state == "needs_login"
    assert transport.logins == 0


def test_identity_auto_login_failure_keeps_the_needs_login_verdict(monkeypatch):
    monkeypatch.setenv("DAILY_CHECKIN_FIXTURE_SITE_ACCOUNT", "account@example.test")
    monkeypatch.setenv("DAILY_CHECKIN_FIXTURE_SITE_PASSWORD", "fixture-password")
    transport = AutoLoginTransport(
        reply({"code": 401, "message": "unauthorized"}, status=401),
        outcome=CheckinError("needs_verification", "rejected"))
    adapter = sub2api_adapter(transport, login_method="sub2api-auto")
    with pytest.raises(CheckinError) as error:
        adapter.identity()
    assert error.value.state == "needs_login"
    assert transport.logins == 1


def test_auto_login_is_not_attempted_without_credentials(monkeypatch):
    monkeypatch.delenv("DAILY_CHECKIN_FIXTURE_SITE_ACCOUNT", raising=False)
    monkeypatch.delenv("DAILY_CHECKIN_FIXTURE_SITE_PASSWORD", raising=False)
    transport = AutoLoginTransport(reply({"code": 401, "message": "unauthorized"}, status=401))
    adapter = sub2api_adapter(transport, login_method="sub2api-auto")
    with pytest.raises(CheckinError) as error:
        adapter.identity()
    assert error.value.state == "needs_login"
    assert transport.logins == 0
    assert "fixture-secret" not in str(error.value)
    assert "private@" not in str(error.value)


@pytest.mark.parametrize("family", ["sub2api", "sidrune"])
def test_boolean_code_zero_is_not_a_success_envelope(family):
    adapter, _ = adapter_for(family, reply({"code": False, "data": {"id": 42}}))
    with pytest.raises(CheckinError):
        adapter.identity()


def test_identity_works_for_an_unbound_user_without_implicitly_binding():
    adapter, _ = adapter_for("newapi", reply({"success": True, "data": {"id": "user-42"}}),
                             expected_uid=None)
    assert adapter.identity().uid == "user-42"
    assert adapter.site.expected_uid is None


@pytest.mark.parametrize("status,body,ctype,expected", [
    (401, {"message": "secret"}, "application/json", "needs_login"),
    (403, {"message": "Account suspended: secret"}, "application/json", "unsupported"),
    (403, "<html>cf-chl-widget: secret</html>", "text/html", "needs_verification"),
    (429, {"message": "secret"}, "application/json", "rate_limited"),
    (503, {"success": True}, "application/json", "uncertain"),
    (302, {"success": True}, "application/json", "needs_login"),
])
def test_http_failures_are_safe_and_not_success(status, body, ctype, expected):
    adapter, _ = adapter_for()
    result = adapter.interpret_submit(reply(body, status=status, content_type=ctype,
                                            headers={"Retry-After": "1234"}), DAY)
    assert result.state == expected
    assert "secret" not in result.message
    if status == 429:
        assert result.retry_after == 1234


def test_transport_exception_is_replaced_with_a_fixed_safe_error():
    adapter, _ = adapter_for("newapi", RuntimeError("https://private.test/?token=fixture-secret"))
    with pytest.raises(CheckinError) as error:
        adapter.identity()
    assert error.value.state == "failed"
    assert "private.test" not in str(error.value)
    assert "fixture-secret" not in str(error.value)
    assert error.value.__suppress_context__


def test_newapi_status_reads_month_and_requires_today_record():
    adapter, transport = adapter_for("newapi", newapi_status(True, [{"checkin_date": DAY}]))
    result = adapter.status(DAY)
    assert (result.state, result.day, result.reward) == ("already", DAY, None)
    assert parse_qs(urlsplit(transport.calls[0][1]).query) == {"month": ["2026-10"]}


def test_newapi_enabled_due_status_is_explicit():
    adapter, _ = adapter_for("newapi", newapi_status(False))
    assert adapter.status(DAY).state == "due"


@pytest.mark.parametrize("response", [
    newapi_status(True),
    newapi_status(True, [{"checkin_date": "2026-10-29"}]),
    newapi_status(False, [{"checkin_date": DAY}]),
    reply({"success": True, "data": {"balance": 100}}),
    newapi_status("false"),
])
def test_newapi_unknown_or_conflicting_status_never_authorizes_submit(response):
    adapter, _ = adapter_for("newapi", response)
    assert adapter.status(DAY).state == "uncertain"


def test_disabled_checkin_is_unsupported():
    adapter, _ = adapter_for("newapi", newapi_status(False, enabled=False))
    assert adapter.status(DAY).state == "unsupported"


@pytest.mark.parametrize("source", ["builtin", "import"])
def test_generic_newapi_import_uses_the_same_dated_receipt(source):
    adapter, _ = adapter_for("newapi", source=source, id="not-a-provider-allowlist-entry")
    result = adapter.interpret_submit(reply({"success": True, "data": {
        "checkin_date": DAY, "quota_awarded": 12500,
    }}), DAY)
    assert (result.state, result.day, result.reward, result.reward_unit) == ("success", DAY, 12500, "quota")


@pytest.mark.parametrize("value", [True, False, -1, float("nan"), float("inf"), "5", 2**63])
def test_invalid_explicit_reward_is_not_accepted(value):
    adapter, _ = adapter_for()
    result = adapter.interpret_submit(reply({"success": True, "data": {
        "checkin_date": DAY, "quota_awarded": value,
    }}), DAY)
    assert result.state == "uncertain"
    assert result.reward is None


@pytest.mark.parametrize("extra", [
    {"checkin_date": "2026-10-29"}, {"day": "2026-10-29"}, {"today": "2026-10-29"},
    {"check_in_date": "2026-10-29"}, {"date": "not-a-date"},
    {"created_at": "2026-10-29T00:00:00Z"},
])
def test_every_explicit_receipt_date_must_match(extra):
    adapter, _ = adapter_for()
    data = {"checkin_date": DAY, "quota_awarded": 5, **extra}
    assert adapter.interpret_submit(reply({"success": True, "data": data}), DAY).state == "uncertain"


def test_explicit_receipt_uid_cannot_disagree_with_the_bound_user():
    adapter, _ = adapter_for()
    with pytest.raises(CheckinError) as error:
        adapter.interpret_submit(reply({"success": True, "data": {
            "checkin_date": DAY, "quota_awarded": 5, "user_id": 43,
        }}), DAY)
    assert error.value.state == "identity_mismatch"


def test_anyrouter_has_no_status_get_and_does_not_claim_already():
    adapter, transport = adapter_for("anyrouter")
    assert adapter.status(DAY).state == "due"
    assert transport.calls == []


@pytest.mark.parametrize("message,state,success", [
    ("\u7b7e\u5230\u6210\u529f", "success", True),
    ("\u4eca\u65e5\u7b7e\u5230\u6210\u529f\uff01", "success", True),
    ("\u4eca\u65e5\u5df2\u7b7e\u5230", "already", False),
    ("\u4eca\u5929\u5df2\u7ecf\u7b7e\u5230", "already", True),
    ("success", "uncertain", True),
    ("not signed in", "uncertain", True),
    ("\u7b7e\u5230\u6210\u529f", "uncertain", False),
])
def test_anyrouter_only_accepts_its_explicit_json_messages(message, state, success):
    adapter, _ = adapter_for("anyrouter")
    result = adapter.interpret_submit(reply({"success": success, "message": message}), DAY)
    assert result.state == state


def test_already_message_cannot_override_an_explicit_wrong_day():
    adapter, _ = adapter_for("anyrouter")
    result = adapter.interpret_submit(reply({"success": True, "message": "\u4eca\u65e5\u5df2\u7b7e\u5230",
                                            "data": {"day": "2026-10-29"}}), DAY)
    assert result.state == "uncertain"


@pytest.mark.parametrize("checked,date,state", [
    (True, DAY, "already"), (False, None, "due"), (True, "2026-10-29", "uncertain"),
    (True, None, "uncertain"), (1, DAY, "uncertain"),
])
def test_sub2api_status_requires_boolean_and_matching_date(checked, date, state):
    response = reply({"code": 0, "data": {"checked_in_today": checked, "check_in_date": date}})
    adapter, transport = adapter_for("sub2api", response)
    assert adapter.status(DAY).state == state
    assert parse_qs(urlsplit(transport.calls[0][1]).query) == {"timezone": ["Asia/Shanghai"]}


@pytest.mark.parametrize("already,state", [(False, "success"), (True, "already"), (None, "uncertain")])
def test_sub2api_submit_requires_already_checked_in_flag(already, state):
    adapter, _ = adapter_for("sub2api")
    result = adapter.interpret_submit(reply({"code": 0, "data": {
        "checked_in_today": True, "check_in_date": DAY, "already_checked_in": already,
    }}), DAY)
    assert result.state == state
    assert result.reward is None


@pytest.mark.parametrize("family", ["sub2api", "sidrune"])
def test_supported_turnstile_token_goes_only_in_the_documented_body(family):
    post = reply({"code": 0, "data": {
        "checked_in_today": True, "check_in_date": DAY, "already_checked_in": False,
    }})
    records = reply({"code": 0, "data": {"items": [
        {"type": "checkin", "created_at": DAY + "T01:00:00+08:00"},
    ]}})
    adapter, transport = adapter_for(family, post, records)
    result = adapter.submit(DAY, token="single-use-fixture-token")
    assert result.state in {"success", "already"}
    method, path, body, headers = transport.calls[0]
    assert method == "POST"
    assert path == adapter.site.checkin_path
    assert body == {"turnstile_token": "single-use-fixture-token"}
    assert headers is None


def test_standard_newapi_turnstile_token_uses_the_documented_encoded_query():
    adapter, transport = adapter_for("newapi", reply({"success": True, "data": {
        "checkin_date": DAY, "quota_awarded": 5,
    }}))
    token = "single+use/fixture=token"
    assert adapter.submit(DAY, token=token).state == "success"
    method, path, body, headers = transport.calls[0]
    assert method == "POST"
    assert urlsplit(path).path == "/api/user/checkin"
    assert parse_qs(urlsplit(path).query) == {"turnstile": [token]}
    assert body == {}
    assert headers is None


@pytest.mark.parametrize("family,path", [("newapi", "/api/user/daily"), ("welfare", "/api/checkin"),
                                         ("anyrouter", "/api/user/sign_in")])
def test_unverified_token_protocol_is_not_guessed(family, path):
    adapter, transport = adapter_for(family, checkin_path=path)
    assert adapter.submit(DAY, token="single-use-fixture-token").state == "unsupported"
    assert transport.calls == []


@pytest.mark.parametrize("checked,day,state", [
    (True, DAY, "already"), (False, DAY, "due"), (True, "2026-10-29", "uncertain"),
    (True, None, "uncertain"),
])
def test_welfare_has_its_own_dated_status(checked, day, state):
    adapter, transport = adapter_for("welfare", reply({"success": True, "data": {
        "checked_today": checked, "today": day,
    }}))
    assert adapter.status(DAY).state == state
    assert transport.calls[0][1] == "/api/checkin"


def test_welfare_generic_post_requires_read_only_dated_reconciliation():
    adapter, transport = adapter_for("welfare", reply({"success": True}), reply({
        "success": True, "data": {"checked_today": True, "today": DAY},
    }))
    assert adapter.submit(DAY).state == "already"
    assert [call[0] for call in transport.calls] == ["POST", "GET"]


def test_sidrune_records_use_timezone_aware_timestamps():
    adapter, transport = adapter_for("sidrune", reply({"code": 0, "data": {"items": [
        {"type": "checkin", "created_at": "2026-10-29T17:00:00Z"},
    ]}}))
    assert adapter.status(DAY).state == "already"
    assert parse_qs(urlsplit(transport.calls[0][1]).query) == {
        "page": ["1"], "page_size": ["20"], "type": ["checkin"],
        "start_date": [DAY], "end_date": [DAY],
    }


@pytest.mark.parametrize("stamp", ["2026-10-30T01:00:00", "invalid", True])
def test_sidrune_unparseable_record_is_uncertain_not_due(stamp):
    adapter, _ = adapter_for("sidrune", reply({"code": 0, "data": {"items": [
        {"type": "checkin", "created_at": stamp},
    ]}}))
    assert adapter.status(DAY).state == "uncertain"


def test_sidrune_empty_complete_records_are_due():
    adapter, _ = adapter_for("sidrune", reply({"code": 0, "data": {"items": [], "total": 0}}))
    assert adapter.status(DAY).state == "due"


def test_agentrouter_checks_logs_before_login_and_stops_if_already():
    adapter, transport = adapter_for("agentrouter", log_reply(checkin_log()), login_method="linuxdo")
    assert adapter.submit(DAY).state == "already"
    assert len(transport.calls) == 1
    assert parse_qs(urlsplit(transport.calls[0][1]).query) == {
        "type": ["4"], "p": ["0"], "page_size": ["20"],
        "start_timestamp": [str(int(datetime.fromisoformat(DAY + "T00:00:00+08:00").timestamp()))],
        "end_timestamp": [str(int(datetime.fromisoformat("2026-10-31T00:00:00+08:00").timestamp()) - 1)],
    }


def test_agentrouter_login_requires_checked_in_for_the_same_uid():
    adapter, transport = adapter_for("agentrouter", log_reply(), reply({
        "success": True, "data": {"id": 42, "checked_in": True},
    }), login_method="github")
    assert adapter.submit(DAY).state == "success"
    assert [call[0] for call in transport.calls] == ["GET", "LOGIN"]


def test_agentrouter_plain_identity_200_is_not_a_login_receipt():
    adapter, transport = adapter_for("agentrouter", log_reply(), reply({
        "success": True, "data": {"id": 42},
    }), log_reply(), login_method="github")
    assert adapter.submit(DAY).state == "uncertain"
    assert [call[0] for call in transport.calls] == ["GET", "LOGIN", "GET"]


def test_agentrouter_plain_identity_can_only_be_reconciled_by_today_log():
    adapter, _ = adapter_for("agentrouter", log_reply(), reply({
        "success": True, "data": {"id": 42},
    }), log_reply(checkin_log()), login_method="github")
    assert adapter.submit(DAY).state == "already"


@pytest.mark.parametrize("extra", [{"id": 43}, {"checkin_date": "2026-10-29"}, {"checked_in": 1}])
def test_agentrouter_rejects_wrong_uid_date_and_boolean_lookalikes(extra):
    adapter, _ = adapter_for("agentrouter")
    response = reply({"success": True, "data": {"id": 42, "checked_in": True, **extra}})
    if "id" in extra:
        with pytest.raises(CheckinError) as error:
            adapter.interpret_submit(response, DAY)
        assert error.value.state == "identity_mismatch"
    else:
        assert adapter.interpret_submit(response, DAY).state == "uncertain"


def test_agentrouter_binding_callback_is_not_a_checkin():
    adapter, _ = adapter_for("agentrouter")
    response = reply({"success": True, "message": "bind", "data": {"id": 42, "checked_in": True}})
    assert adapter.interpret_submit(response, DAY).state == "uncertain"


def test_agentrouter_unsupported_login_method_does_not_mutate():
    adapter, transport = adapter_for("agentrouter", log_reply(), login_method="manual")
    assert adapter.submit(DAY).state == "unsupported"
    assert [call[0] for call in transport.calls] == ["GET"]


def test_log_page_that_is_not_complete_cannot_be_used_to_authorize_login():
    adapter, _ = adapter_for("agentrouter", log_reply(total=30))
    assert adapter.status(DAY).state == "uncertain"


def test_old_agentrouter_log_is_not_today_evidence():
    adapter, _ = adapter_for("agentrouter", log_reply(checkin_log("2026-10-29")))
    assert adapter.status(DAY).state == "uncertain"


def test_unknown_family_is_unsupported_without_any_requests():
    adapter, transport = adapter_for("unknown-family")
    assert adapter.status(DAY).state == "unsupported"
    assert adapter.submit(DAY).state == "unsupported"
    assert transport.calls == []


@pytest.mark.parametrize("day", ["20261030", "2026-10-30&token=x", "2026-02-30", ""])
def test_invalid_day_cannot_enter_a_status_query(day):
    adapter, transport = adapter_for()
    with pytest.raises(CheckinError):
        adapter.status(day)
    assert transport.calls == []


def test_unbound_identity_rejects_conflicting_id_aliases():
    adapter, _ = adapter_for("newapi", reply({"success": True, "data": {"id": 42, "uid": 43}}),
                             expected_uid=None)
    with pytest.raises(CheckinError) as error:
        adapter.identity()
    assert error.value.state == "identity_mismatch"


def test_giant_integer_reward_is_an_uncertain_receipt_not_an_exception():
    adapter, _ = adapter_for()
    result = adapter.interpret_submit(reply({"success": True, "data": {
        "checkin_date": DAY, "quota_awarded": 10**500,
    }}), DAY)
    assert result.state == "uncertain"
    assert result.reward is None


def test_zero_reward_is_valid_but_not_invented_for_already():
    adapter, _ = adapter_for()
    result = adapter.interpret_submit(reply({"success": True, "data": {
        "checkin_date": DAY, "quota_awarded": 0,
    }}), DAY)
    assert result.state == "success"
    assert result.reward == 0
    already = adapter.interpret_submit(reply({"success": True, "message": "\u4eca\u65e5\u5df2\u7b7e\u5230",
                                             "data": {"checkin_date": DAY, "quota_awarded": 5}}), DAY)
    assert already.state == "already"
    assert already.reward is None


@pytest.mark.parametrize("record", [{"checkin_date": "bad-date"}, {"checkin_date": "2026-02-30"}])
def test_malformed_newapi_records_do_not_authorize_a_mutation(record):
    adapter, _ = adapter_for("newapi", newapi_status(False, [record]))
    assert adapter.status(DAY).state == "uncertain"


def test_historical_record_for_a_different_user_is_an_identity_mismatch():
    adapter, _ = adapter_for("newapi", newapi_status(False, [{"checkin_date": "2026-10-29", "user_id": 43}]))
    with pytest.raises(CheckinError) as error:
        adapter.status(DAY)
    assert error.value.state == "identity_mismatch"


@pytest.mark.parametrize("family,response", [
    ("agentrouter", log_reply({"type": 4, "created_at": 1793325600})),
    ("agentrouter", log_reply({"content": "invalid", "created_at": 1793325600})),
    ("sidrune", reply({"code": 0, "data": {"items": [{"created_at": DAY + "T01:00:00+08:00"}]}})),
])
def test_unknown_log_record_schema_is_uncertain(family, response):
    adapter, _ = adapter_for(family, response)
    assert adapter.status(DAY).state == "uncertain"


def test_agentrouter_future_log_does_not_authorize_a_login():
    adapter, _ = adapter_for("agentrouter", log_reply(checkin_log("2026-10-31")))
    assert adapter.status(DAY).state == "uncertain"


def test_agentrouter_stale_requested_day_cannot_trigger_fresh_login():
    adapter, transport = adapter_for("agentrouter", log_reply(), login_method="github")
    adapter._current_day = lambda: "2026-10-31"
    assert adapter.submit(DAY).state == "uncertain"
    assert [call[0] for call in transport.calls] == ["GET"]


def test_agentrouter_login_crossing_midnight_cannot_credit_the_old_day():
    adapter, transport = adapter_for("agentrouter", log_reply(), reply({
        "success": True, "data": {"id": 42, "checked_in": True},
    }), login_method="github")
    days = iter([DAY, "2026-10-31"])
    adapter._current_day = lambda: next(days)
    assert adapter.submit(DAY).state == "uncertain"
    assert [call[0] for call in transport.calls] == ["GET", "LOGIN"]


def test_agentrouter_wrong_login_identity_is_rejected_even_without_checked_in():
    adapter, _ = adapter_for("agentrouter")
    with pytest.raises(CheckinError) as error:
        adapter.interpret_submit(reply({"success": True, "data": {"id": 43, "checked_in": False}}), DAY)
    assert error.value.state == "identity_mismatch"


def test_disabled_site_never_dispatches_a_mutation():
    adapter, transport = adapter_for("newapi", enabled=False)
    assert adapter.submit(DAY).state == "unsupported"
    assert transport.calls == []


@pytest.mark.parametrize("token", ["with\x00nul", "with\x7fdelete", "with\nnewline", ""])
def test_invalid_token_is_rejected_without_a_request(token):
    adapter, transport = adapter_for("newapi")
    with pytest.raises(CheckinError) as error:
        adapter.submit(DAY, token=token)
    assert error.value.state == "needs_verification"
    assert transport.calls == []


def test_site_retry_after_longer_than_one_day_is_preserved():
    adapter, _ = adapter_for()
    result = adapter.interpret_submit(reply({}, status=429, headers={"Retry-After": "172800"}), DAY)
    assert result.retry_after == 172800


def test_site_retry_after_http_date_is_respected(monkeypatch):
    from daily_checkin import adapters

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat("2026-10-30T00:00:00+00:00").astimezone(tz)

    monkeypatch.setattr(adapters, "datetime", FixedDatetime)
    adapter, _ = adapter_for()
    result = adapter.interpret_submit(reply({}, status=429, headers={
        "Retry-After": "Fri, 30 Oct 2026 01:00:00 GMT",
    }), DAY)
    assert result.retry_after == 3600


def test_failed_read_does_not_claim_a_mutation_may_have_happened():
    adapter, transport = adapter_for("newapi", CheckinError("failed", "fixture-secret"))
    with pytest.raises(CheckinError) as error:
        adapter.status(DAY)
    assert error.value.state == "failed"
    assert "fixture-secret" not in str(error.value)
    assert [call[0] for call in transport.calls] == ["GET"]


def test_failed_mutation_remains_uncertain_even_when_transport_says_failed():
    adapter, transport = adapter_for("newapi", CheckinError("failed", "fixture-secret"))
    with pytest.raises(CheckinError) as error:
        adapter.submit(DAY)
    assert error.value.state == "uncertain"
    assert "fixture-secret" not in str(error.value)
    assert [call[0] for call in transport.calls] == ["POST"]


def test_failed_fresh_login_remains_uncertain_and_is_not_replayed():
    adapter, transport = adapter_for("agentrouter", log_reply(), CheckinError("failed", "fixture-secret"),
                                     login_method="github")
    with pytest.raises(CheckinError) as error:
        adapter.submit(DAY)
    assert error.value.state == "uncertain"
    assert "fixture-secret" not in str(error.value)
    assert [call[0] for call in transport.calls] == ["GET", "LOGIN"]


def test_untrusted_transport_retry_after_is_not_reflected():
    adapter, _ = adapter_for("newapi", CheckinError("rate_limited", "fixture-secret", "header-secret"))
    with pytest.raises(CheckinError) as error:
        adapter.identity()
    assert error.value.state == "rate_limited"
    assert error.value.retry_after is None


@pytest.mark.parametrize("day,start,end,seconds", [
    ("2026-03-08", "2026-03-08T00:00:00-05:00", "2026-03-09T00:00:00-04:00", 23 * 3600),
    ("2026-11-01", "2026-11-01T00:00:00-04:00", "2026-11-02T00:00:00-05:00", 25 * 3600),
])
def test_agentrouter_day_filter_respects_both_dst_transitions(day, start, end, seconds):
    adapter, transport = adapter_for("agentrouter", log_reply(), timezone="America/New_York")
    assert adapter.status(day).state == "due"
    query = parse_qs(urlsplit(transport.calls[0][1]).query)
    assert int(query["start_timestamp"][0]) == int(datetime.fromisoformat(start).timestamp())
    assert int(query["end_timestamp"][0]) == int(datetime.fromisoformat(end).timestamp()) - 1
    assert int(query["end_timestamp"][0]) - int(query["start_timestamp"][0]) + 1 == seconds


def test_agentrouter_filtered_page_must_not_contain_out_of_range_rows():
    adapter, _ = adapter_for("agentrouter", log_reply(checkin_log(), checkin_log("2026-10-29")))
    assert adapter.status(DAY).state == "uncertain"


def test_agentrouter_timestamp_type_and_end_boundary_are_not_guessed():
    end = datetime.fromisoformat("2026-10-31T00:00:00+08:00").timestamp() - 1
    for stamp in (DAY + "T01:00:00+08:00", end + 0.5):
        adapter, _ = adapter_for("agentrouter", log_reply(checkin_log(created_at=stamp)))
        assert adapter.status(DAY).state == "uncertain"


@pytest.mark.parametrize("stamp", ["2026-10-29T01:00:00+08:00", 1793300400])
def test_sidrune_day_filtered_records_reject_out_of_range_or_unknown_timestamp_schema(stamp):
    adapter, _ = adapter_for("sidrune", reply({"code": 0, "data": {"items": [
        {"type": "checkin", "created_at": stamp},
    ]}}))
    assert adapter.status(DAY).state == "uncertain"


_UNDATED_RECEIPTS = [
    ("anyrouter", reply({"success": True, "message": "\u7b7e\u5230\u6210\u529f"})),
    ("anyrouter", reply({"success": False, "message": "\u4eca\u65e5\u5df2\u7b7e\u5230"})),
    ("newapi", reply({"success": False, "message": "\u4eca\u65e5\u5df2\u7b7e\u5230"})),
    ("welfare", reply({"success": False, "message": "\u4eca\u65e5\u5df2\u7b7e\u5230\uff0c\u660e\u5929\u518d\u6765\u5427"},
                       status=400)),
]


@pytest.mark.parametrize("family,response", _UNDATED_RECEIPTS)
def test_undated_post_crossing_midnight_cannot_credit_the_old_day(family, response):
    adapter, transport = adapter_for(family, response)
    current = [DAY]
    request = transport.request

    def crossing_request(*args, **kwargs):
        current[0] = "2026-10-31"
        return request(*args, **kwargs)

    adapter._current_day = lambda: current[0]
    transport.request = crossing_request
    result = adapter.submit(DAY)
    assert result.state == "uncertain"
    assert [call[0] for call in transport.calls] == ["POST"]


@pytest.mark.parametrize("family,response", _UNDATED_RECEIPTS)
def test_pure_parser_cannot_attribute_undated_text_to_a_different_current_day(family, response):
    adapter, _ = adapter_for(family)
    adapter._current_day = lambda: "2026-10-31"
    assert adapter.interpret_submit(response, DAY).state == "uncertain"


@pytest.mark.parametrize("family,response", _UNDATED_RECEIPTS)
def test_undated_same_day_post_still_uses_only_its_explicit_message(family, response):
    adapter, _ = adapter_for(family, response)
    assert adapter.submit(DAY).state in {"success", "already"}


def test_explicit_dated_receipt_is_valid_even_when_response_arrives_after_midnight():
    adapter, transport = adapter_for("newapi", reply({"success": True, "data": {
        "checkin_date": DAY, "quota_awarded": 5,
    }}))
    days = iter([DAY, "2026-10-31"])
    adapter._current_day = lambda: next(days)
    result = adapter.submit(DAY)
    assert (result.state, result.day, result.reward) == ("success", DAY, 5)
    assert len(transport.calls) == 1


def test_agentrouter_explicit_old_day_receipt_survives_a_midnight_response():
    adapter, _ = adapter_for("agentrouter", log_reply(), reply({"success": True, "data": {
        "id": 42, "checked_in": True, "checkin_date": DAY,
    }}), login_method="github")
    days = iter([DAY, "2026-10-31"])
    adapter._current_day = lambda: next(days)
    assert adapter.submit(DAY).state == "success"
