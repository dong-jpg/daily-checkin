"""Browser boundary tests; all accounts, pages and responses are synthetic."""

import importlib
import importlib.util
import json
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import Response

from daily_checkin.config import validate_request_path
from daily_checkin.models import Challenge, CheckinError, HttpResponse, SiteConfig


SITE = SiteConfig("fixture", "Fixture", "https://fixture.example", expected_uid="7")
SECRET = "synthetic-do-not-return-this"


def browser_module():
    assert importlib.util.find_spec("daily_checkin.browser") is not None, "Browser boundary not implemented"
    return importlib.import_module("daily_checkin.browser")


class FakePage:
    def __init__(self, url=SITE.origin + SITE.page_path, *, result=None, error=None):
        self.url = url
        self.result = result if result is not None else {
            "status": 200, "data": {"success": True, "data": {"id": "7"}},
            "content_type": "application/json", "headers": {},
        }
        self.error = error
        self.evaluations = []
        self.closed = False
        self.routes = []
        self.events = {}
        self.controls = []
        self.navigations = []
        self.waits = []
        self.main_frame = object()
        self.goto_error = None
        self.goto_hook = None
        self.wait_hook = None
        self.init_scripts = []

    def evaluate(self, source, payload=None):
        self.evaluations.append((source, payload))
        if self.error:
            raise self.error
        if isinstance(payload, dict) and payload.get("operation") == "clear_auth_state":
            return True
        if isinstance(payload, dict) and payload.get("operation") in {"arm_fresh_evidence", "clear_fresh_evidence"}:
            return True
        if isinstance(payload, dict) and payload.get("operation") == "read_fresh_evidence":
            return None
        if isinstance(payload, dict) and "request_nonce" in payload:
            request = FakeRequest(self, payload["origin"] + payload["path"], payload["method"],
                                  payload["request_nonce"])
            route = FakeRoute(request)
            for handler in self.routes:
                handler(route)
            assert route.action == "continue"
        return self.result

    def is_closed(self):
        return self.closed

    def route(self, pattern, handler):
        self.routes.append(handler)

    def add_init_script(self, script):
        self.init_scripts.append(script)

    def unroute(self, pattern, handler):
        self.routes.remove(handler)

    def goto(self, url, **kwargs):
        if self.goto_error:
            raise self.goto_error
        self.url = url
        self.navigations.append(url)
        if self.goto_hook:
            self.goto_hook(self)

    def close(self):
        self.closed = True

    def on(self, name, handler):
        self.events.setdefault(name, []).append(handler)

    def remove_listener(self, name, handler):
        self.events[name].remove(handler)

    def emit(self, name, value):
        for handler in self.events.get(name, [])[:]:
            handler(value)

    def get_by_role(self, role, *, name):
        return FakeLocator([control for control in self.controls
                            if control["role"] == role and name.fullmatch(control["name"])])

    def wait_for_timeout(self, milliseconds):
        self.waits.append(milliseconds)
        if self.wait_hook:
            self.wait_hook()


class FakeLocator:
    def __init__(self, controls):
        self.controls = controls

    def or_(self, other):
        return FakeLocator(self.controls + other.controls)

    def count(self):
        return len(self.controls)

    def nth(self, index):
        return FakeLocator([self.controls[index]])

    def is_visible(self):
        return self.controls[0].get("visible", True)

    def click(self, **kwargs):
        control = self.controls[0]
        control["clicks"] = control.get("clicks", 0) + 1
        if control.get("action"):
            control["action"]()


class FakeRequest:
    def __init__(self, page, url, method="GET", marker=None, navigation=False):
        self.url, self.method, self.marker = url, method, marker
        self.frame = page.main_frame
        self.resource_type = "document" if navigation else "fetch"
        self.navigation = navigation

    def header_value(self, name):
        assert name.lower() == "x-daily-checkin-request"
        return self.marker

    def is_navigation_request(self):
        return self.navigation


class FakeRoute:
    def __init__(self, request):
        self.request = request
        self.action = None

    def abort(self, *args):
        self.action = "abort"

    def continue_(self, **kwargs):
        self.action = "continue"


def transport(site=SITE, page=None):
    return browser_module().BrowserTransport(site, page or FakePage())


def test_reject_absolute_request_path():
    with pytest.raises(ValueError):
        validate_request_path("https://other.example/steal")


@pytest.mark.parametrize("method,path", [
    ("GET", "https://other.example/steal"),
    ("GET", "//other.example/steal"),
    ("GET", "/%2fother.example/steal"),
    ("GET", "/api/user/../token"),
    ("GET", "/api/user/self#fragment"),
    ("GET", "/api/token/"),
    ("POST", "/api/user/self"),
    ("PUT", "/api/user/checkin"),
    ("DELETE", "/api/user/checkin"),
    ("GET", "/api/user/self?redirect=https://other.example"),
    ("GET", "/api/user/checkin?month=2026-99"),
    ("GET", "/api/user/checkin?month=2026-10&month=2026-09"),
    ("POST", "/api/user/checkin?next=bad"),
])
def test_request_rejects_unregistered_method_path_or_query(method, path):
    page = FakePage()
    instance = transport(page=page)
    with pytest.raises(ValueError):
        instance.request(method, path)
    assert page.evaluations == []


@pytest.mark.parametrize("url", [
    "https://other.example/console/personal",
    "https://fixture.example.other.example/console/personal",
    "http://fixture.example/console/personal",
    "about:blank",
])
def test_current_page_origin_is_checked_before_reading_storage(url):
    page = FakePage(url)
    with pytest.raises(CheckinError) as caught:
        transport(page=page).request("GET", SITE.user_path)
    assert caught.value.state == "needs_login"
    assert page.evaluations == []


@pytest.mark.parametrize("method,path,body", [
    ("GET", "/api/user/self", None),
    ("GET", "/api/user/checkin", None),
    ("GET", "/api/user/checkin?month=2026-10", None),
    ("POST", "/api/user/checkin", {}),
])
def test_registered_requests_return_the_shared_response_type(method, path, body):
    page = FakePage()
    response = transport(page=page).request(method, path, json_body=body)
    assert response == HttpResponse(200, {"success": True, "data": {"id": "7"}})
    assert page.evaluations[-1][1]["origin"] == SITE.origin
    assert page.evaluations[-1][1]["path"] == path


@pytest.mark.parametrize("family,user_path,status_path,query", [
    ("sub2api", "/api/v1/auth/me", "/api/v1/check-in/status", "timezone=Asia%2FShanghai"),
    ("sidrune", "/api/v1/auth/me", "/api/v1/welfare/records",
     "page=1&page_size=20&type=checkin&start_date=2026-10-30&end_date=2026-10-30"),
    ("agentrouter", "/api/user/self", "/api/log/self", "type=4&p=0&page_size=20"),
])
def test_registered_family_status_queries(family, user_path, status_path, query):
    site = replace(SITE, family=family, user_path=user_path, status_path=status_path)
    assert transport(site).request("GET", status_path + "?" + query).status == 200


@pytest.mark.parametrize("headers", [
    {"Authorization": "Bearer " + SECRET},
    {"Cookie": "session=" + SECRET},
    {"Host": "other.example"},
    {"X-Unregistered": SECRET},
    {"New-Api-User": "8"},
    {"New-Api-User": "7\r\nCookie: " + SECRET},
])
def test_request_rejects_unregistered_or_conflicting_headers(headers):
    page = FakePage()
    with pytest.raises(ValueError):
        transport(page=page).request("GET", SITE.user_path, headers=headers)
    assert page.evaluations == []


def test_get_body_is_rejected_before_network():
    page = FakePage()
    with pytest.raises(ValueError):
        transport(page=page).request("GET", SITE.user_path, json_body={"x": 1})
    assert page.evaluations == []


def test_timeout_has_fixed_safe_message_and_suppresses_raw_exception():
    page = FakePage(error=PlaywrightTimeoutError("timeout https://fixture.example/?token=" + SECRET))
    with pytest.raises(CheckinError) as caught:
        transport(page=page).request("POST", SITE.checkin_path, json_body={})
    assert str(caught.value) == "Browser request timed out"
    assert SECRET not in str(caught.value)
    assert caught.value.__suppress_context__


def test_generic_browser_failure_has_fixed_safe_message():
    page = FakePage(error=RuntimeError("Authorization: Bearer " + SECRET))
    with pytest.raises(CheckinError) as caught:
        transport(page=page).request("GET", SITE.user_path)
    assert str(caught.value) == "Browser request failed"
    assert caught.value.__suppress_context__


def test_non_json_response_drops_raw_html_and_unsafe_headers():
    page = FakePage(result={"status": 502, "data": "<html>" + SECRET + "</html>",
                           "content_type": "text/html; charset=utf-8",
                           "headers": {"Set-Cookie": SECRET, "Authorization": SECRET}})
    assert transport(page=page).request("GET", SITE.user_path) == HttpResponse(502, None, "text/html")


def test_response_keeps_only_safe_retry_after_header_and_no_secret_fields():
    page = FakePage(result={"status": 429,
                           "data": {"success": False, "access_token": SECRET,
                                    "data": {"id": "7", "refresh_token": SECRET,
                                             "nested": [{"password": SECRET, "checked_in": True}]}},
                           "content_type": "application/json",
                           "headers": {"Retry-After": "120", "Set-Cookie": SECRET}})
    response = transport(page=page).request("GET", SITE.user_path)
    assert response.headers == {"retry-after": "120"}
    assert SECRET not in repr(response)
    assert response.data["data"]["nested"] == [{"checked_in": True}]


@pytest.mark.parametrize("result,message", [
    ({"error": "timeout"}, "Browser request timed out"),
    ({"error": "origin"}, "Browser page left the selected site"),
    ({"error": "redirect"}, "Browser request failed"),
    ({"status": True, "data": {}}, "Invalid browser response"),
    ({"status": 900, "data": {}}, "Invalid browser response"),
    ([], "Invalid browser response"),
])
def test_untrusted_evaluation_results_fail_safely(result, message):
    with pytest.raises(CheckinError) as caught:
        transport(page=FakePage(result=result)).request("GET", SITE.user_path)
    assert str(caught.value) == message


def test_post_to_agentrouter_signin_is_not_a_supported_transport_operation():
    site = replace(SITE, family="agentrouter", checkin_path="/api/user/sign_in", status_path="/api/log/self")
    with pytest.raises(ValueError):
        transport(site).request("POST", site.checkin_path, json_body={})


def test_newapi_turnstile_query_only_on_registered_post():
    instance = transport()
    assert instance.request("POST", SITE.checkin_path + "?turnstile=fixture%2Btoken", json_body={}).status == 200
    with pytest.raises(ValueError):
        instance.request("GET", SITE.checkin_path + "?turnstile=fixture")


def test_background_mutation_is_blocked_and_request_grant_is_single_use():
    page = FakePage()
    instance = transport(page=page)
    assert len(page.routes) == 1
    guard = page.routes[0]
    background = FakeRoute(FakeRequest(page, SITE.origin + SITE.checkin_path, "POST"))
    guard(background)
    assert background.action == "abort"

    routes = []

    def evaluate(source, payload):
        nonce = payload["request_nonce"]
        assert len(nonce) >= 24
        for marker in (None, "wrong-marker", nonce, nonce):
            route = FakeRoute(FakeRequest(page, SITE.origin + SITE.checkin_path, "POST", marker))
            guard(route)
            routes.append(route)
        return page.result

    page.evaluate = evaluate
    assert instance.request("POST", SITE.checkin_path, json_body={}).status == 200
    assert [route.action for route in routes] == ["abort", "abort", "continue", "abort"]


def test_background_unknown_mutations_and_cross_origin_navigation_are_blocked():
    page = FakePage()
    transport(page=page)
    assert page.routes
    for request in [FakeRequest(page, SITE.origin + "/api/token/", "POST"),
                    FakeRequest(page, "https://other.example/steal", navigation=True)]:
        route = FakeRoute(request)
        page.routes[0](route)
        assert route.action == "abort"


class FakeRuntime:
    def __init__(self):
        self.launches = []
        self.contexts = []
        self.stops = 0
        self.chromium = self
        self.launch_error = None
        self.new_page_hook = None
        self.now = 0.0

    def start(self):
        return self

    def stop(self):
        self.stops += 1

    def monotonic(self):
        return self.now

    def advance(self):
        self.now += 0.25

    def launch_persistent_context(self, user_data_dir, **kwargs):
        self.launches.append((Path(user_data_dir), kwargs))
        if self.launch_error:
            raise self.launch_error
        context = FakeContext(self)
        self.contexts.append(context)
        return context


class FakeContext:
    def __init__(self, runtime):
        self.runtime = runtime
        self.pages = [FakePage("about:blank")]
        self.closed = False

    def new_page(self):
        page = FakePage("about:blank")
        page.wait_hook = self.runtime.advance
        if self.runtime.new_page_hook:
            self.runtime.new_page_hook(page)
        self.pages.append(page)
        return page

    def close(self):
        self.closed = True
        for page in self.pages:
            page.close()


def install_runtime(monkeypatch):
    module = browser_module()
    runtime = FakeRuntime()
    monkeypatch.setattr(module, "sync_playwright", lambda: runtime, raising=False)
    monkeypatch.setattr(module, "time", runtime, raising=False)
    return runtime


def test_factory_uses_one_dedicated_persistent_profile_and_distinct_pages(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    factory = browser_module().BrowserFactory(tmp_path)
    pages = []
    for site in (SITE, replace(SITE, id="second", origin="https://second.example")):
        with factory.open(site) as instance:
            pages.append(instance.page)
            assert runtime.contexts[-1].pages[0].closed
            assert instance.page.url == site.origin + site.page_path
            assert instance.request("GET", site.user_path).status == 200
        assert pages[-1].closed
    assert pages[0] is not pages[1]
    assert [launch[0] for launch in runtime.launches] == [tmp_path / "browser-profile"] * 2
    for _, options in runtime.launches:
        assert options["headless"] is True
        assert options["service_workers"] == "block"
        assert options["accept_downloads"] is False
        assert "channel" not in options and "executable_path" not in options
    assert runtime.stops == 2


def test_factory_profile_reentry_from_another_instance_is_refused(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    first = browser_module().BrowserFactory(tmp_path)
    second = browser_module().BrowserFactory(tmp_path)
    with first.open(SITE):
        with pytest.raises(CheckinError) as caught:
            with second.open(SITE):
                pytest.fail("A second instance must not share the profile")
        assert caught.value.state == "failed"
    assert len(runtime.launches) == 1
    with second.open(SITE):
        pass
    assert len(runtime.launches) == 2


def test_factory_releases_resources_without_deleting_profile_on_caller_error(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    factory = browser_module().BrowserFactory(tmp_path)
    with pytest.raises(LookupError):
        with factory.open(SITE):
            (tmp_path / "browser-profile" / "fixture-session").write_text("synthetic", encoding="ascii")
            raise LookupError("caller failure")
    assert runtime.contexts[0].closed and runtime.stops == 1
    assert (tmp_path / "browser-profile" / "fixture-session").exists()
    with factory.open(SITE):
        pass


def test_factory_launch_failure_is_safe_and_releases_profile_guard(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    runtime.launch_error = RuntimeError("private-profile/?token=" + SECRET)
    factory = browser_module().BrowserFactory(tmp_path)
    with pytest.raises(CheckinError) as caught:
        with factory.open(SITE):
            pass
    assert str(caught.value) == "Dedicated browser could not be opened"
    assert caught.value.__suppress_context__
    assert runtime.stops == 1
    runtime.launch_error = None
    with factory.open(SITE):
        pass


def test_factory_navigation_failure_closes_context_and_sanitizes_error(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    runtime.new_page_hook = lambda page: setattr(page, "goto_error", RuntimeError("url?code=" + SECRET))
    with pytest.raises(CheckinError) as caught:
        with browser_module().BrowserFactory(tmp_path).open(SITE):
            pass
    assert str(caught.value) == "Dedicated browser could not be opened"
    assert runtime.contexts[0].closed and runtime.stops == 1


def test_localhost_requires_explicit_test_only_opt_in(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    site = replace(SITE, origin="http://127.0.0.1:18976")
    with pytest.raises(ValueError):
        with browser_module().BrowserFactory(tmp_path).open(site):
            pass
    assert not runtime.launches
    with browser_module().BrowserFactory(tmp_path, allow_test_localhost=True).open(site):
        pass


def test_interactive_login_is_headed_and_returns_only_server_identity(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    identity = browser_module().BrowserFactory(tmp_path).login(SITE, timeout=2)
    assert identity.uid == "7"
    assert runtime.launches[0][0] == tmp_path / "browser-profile"
    assert runtime.launches[0][1]["headless"] is False
    assert runtime.contexts[0].pages[-1].navigations == [SITE.origin + SITE.login_path]
    assert runtime.contexts[0].closed and runtime.stops == 1


@pytest.mark.parametrize("data,state", [
    ({"success": True, "data": {"id": "8"}}, "identity_mismatch"),
    ({"success": True, "data": {"id": True}}, "unsupported"),
    ({"success": True, "data": {"id": ""}}, "unsupported"),
    ({"success": True}, "unsupported"),
])
def test_login_rejects_mismatched_and_malformed_identity(tmp_path, monkeypatch, data, state):
    runtime = install_runtime(monkeypatch)
    runtime.new_page_hook = lambda page: page.result.update(data=data)
    with pytest.raises(CheckinError) as caught:
        browser_module().BrowserFactory(tmp_path).login(SITE, timeout=2)
    assert caught.value.state == state
    assert runtime.contexts[0].closed


def test_login_times_out_safely_without_saving_unverified_identity(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    runtime.new_page_hook = lambda page: page.result.update(status=401, data={"message": SECRET})
    with pytest.raises(CheckinError) as caught:
        browser_module().BrowserFactory(tmp_path).login(SITE, timeout=1)
    assert caught.value.state == "needs_login"
    assert str(caught.value) == "Login was not confirmed before the timeout"
    assert runtime.contexts[0].closed


@pytest.mark.parametrize("name", ["GitHub", "Continue with GitHub", "Sign in with GitHub"])
def test_provider_selection_uses_only_one_exact_site_login_control(tmp_path, monkeypatch, name):
    runtime = install_runtime(monkeypatch)
    correct = {"role": "button", "name": name}
    misleading = {"role": "button", "name": "Authorize GitHub application"}
    unrelated = {"role": "link", "name": "GitHub documentation"}
    runtime.new_page_hook = lambda page: page.controls.extend([correct, misleading, unrelated])
    identity = browser_module().BrowserFactory(tmp_path).login(replace(SITE, login_method="github"), timeout=2)
    assert identity.uid == "7"
    assert correct.get("clicks") == 1
    assert not misleading.get("clicks") and not unrelated.get("clicks")


def test_provider_consent_page_is_not_clicked_automatically(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    consent = {"role": "button", "name": "GitHub"}

    def prepare(page):
        page.controls.append(consent)
        page.goto_hook = lambda loaded: setattr(loaded, "url", "https://github.com/login/oauth/authorize?code=" + SECRET)

    runtime.new_page_hook = prepare
    with pytest.raises(CheckinError) as caught:
        browser_module().BrowserFactory(tmp_path).login(replace(SITE, login_method="github"), timeout=1)
    assert caught.value.state == "needs_login"
    assert not consent.get("clicks")


def test_ambiguous_provider_buttons_are_never_clicked(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    controls = [{"role": "button", "name": "LinuxDO"}, {"role": "link", "name": "LinuxDO"}]
    runtime.new_page_hook = lambda page: page.controls.extend(controls)
    with pytest.raises(CheckinError) as caught:
        browser_module().BrowserFactory(tmp_path).login(replace(SITE, login_method="linuxdo"), timeout=1)
    assert caught.value.state == "needs_login"
    assert not any(control.get("clicks") for control in controls)


def test_challenge_reads_only_public_widget_metadata_and_removes_url_query():
    page = FakePage(SITE.origin + SITE.page_path + "?code=" + SECRET,
                    result={"sitekey": "fixture-sitekey", "action": "checkin", "cdata": "public_context"})
    found = transport(page=page).detect_challenge()
    assert found == Challenge(SITE.origin + SITE.page_path, "fixture-sitekey", "checkin", "public_context")
    assert SECRET not in repr(found)


@pytest.mark.parametrize("metadata", [
    {"sitekey": "<script>"},
    {"sitekey": "fixture-sitekey", "action": "https://bad.example?token=" + SECRET},
    {"sitekey": "fixture-sitekey", "cdata": "x" * 256},
    {"sitekey": True},
])
def test_malformed_widget_metadata_is_not_sent_to_a_solver(metadata):
    site = replace(SITE, family="welfare")
    assert transport(site, FakePage(result=metadata)).detect_challenge() is None


def test_newapi_challenge_can_use_documented_public_status_without_clicking():
    page = FakePage()

    def evaluate(source, payload):
        if payload.get("method"):
            assert payload["path"] == "/api/status"
            route = FakeRoute(FakeRequest(page, SITE.origin + "/api/status", "GET", payload["request_nonce"]))
            page.routes[0](route)
            return {"status": 200, "content_type": "application/json", "headers": {},
                    "data": {"success": True, "data": {"turnstile_check": True,
                                                        "turnstile_site_key": "fixture-sitekey"}}}
        return None

    page.evaluate = evaluate
    assert transport(page=page).detect_challenge() == Challenge(SITE.origin + SITE.page_path, "fixture-sitekey")
    assert page.controls == []


def test_cross_origin_challenge_is_never_read():
    page = FakePage("https://other.example/", result={"sitekey": "fixture-sitekey"})
    with pytest.raises(CheckinError):
        transport(page=page).detect_challenge()
    assert page.evaluations == []


class FakeLoginResponse:
    def __init__(self, request, payload, *, status=200):
        self.request = request
        self.status = status
        self.payload = payload

    def header_value(self, name):
        return "application/json" if name.lower() == "content-type" else None

    def body(self):
        return json.dumps(self.payload).encode()


AGENT_SITE = replace(SITE, id="agent-fixture", family="agentrouter", login_method="github",
                     checkin_path="/api/user/sign_in", status_path="/api/log/self")


def fresh_transport(monkeypatch, *, site=AGENT_SITE, callback=None, callback_url=None, callback_page=None):
    module = browser_module()
    clock = FakeRuntime()
    monkeypatch.setattr(module, "time", clock)
    page = FakePage()
    page.wait_hook = clock.advance

    def action():
        if callback is None:
            return
        request = FakeRequest(callback_page or page, callback_url or site.origin + "/api/oauth/github?code=" + SECRET)
        page.emit("request", request)
        page.url = site.origin + site.page_path
        page.emit("response", FakeLoginResponse(request, callback))

    page.controls = [{"role": "button", "name": "GitHub", "action": action}]
    return module.BrowserTransport(site, page), page


@pytest.mark.parametrize("site,method", [
    (SITE, "github"),
    (replace(AGENT_SITE, expected_uid=None), "github"),
    (AGENT_SITE, "manual"),
    (AGENT_SITE, "linuxdo"),
])
def test_fresh_login_requires_bound_agentrouter_and_configured_provider(monkeypatch, site, method):
    instance, page = fresh_transport(monkeypatch, site=site)
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login(method)
    assert caught.value.state == "needs_login"
    assert not page.navigations and not page.controls[0].get("clicks")


def test_fresh_login_checks_identity_before_any_login_navigation(monkeypatch):
    instance, page = fresh_transport(monkeypatch)
    page.result["data"]["data"]["id"] = "8"
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login("github")
    assert caught.value.state == "identity_mismatch"
    assert not page.navigations


def test_fresh_login_returns_only_actual_callback_evidence_after_uid_verification(monkeypatch):
    callback = {"success": True, "data": {"id": "7", "checked_in": True, "checkin_date": "2026-10-30",
                                         "quota_awarded": 5, "access_token": SECRET},
                "message": "https://fixture.example/?token=" + SECRET}
    instance, page = fresh_transport(monkeypatch, callback=callback)
    response = instance.fresh_login("github")
    assert response.data == {"success": True, "data": {"id": "7", "checked_in": True,
                                                       "checkin_date": "2026-10-30", "quota_awarded": 5},
                             "message": ""}
    assert SECRET not in repr(response)
    assert len([item for item in page.evaluations if item[1].get("method") == "GET"]) >= 2
    assert not page.events.get("response") and not page.events.get("request")


def test_fresh_login_without_receipt_returns_no_fabricated_checkin(monkeypatch):
    instance, _ = fresh_transport(monkeypatch, callback={"success": True, "data": {"id": "7"}})
    response = instance.fresh_login("github")
    assert "checked_in" not in response.data["data"]


@pytest.mark.parametrize("callback", [
    {"success": True, "data": {"id": "8", "checked_in": True}},
    {"success": True, "data": {"id": True, "checked_in": True}},
])
def test_fresh_callback_wrong_or_malformed_uid_cannot_be_evidence(monkeypatch, callback):
    instance, _ = fresh_transport(monkeypatch, callback=callback)
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login("github")
    assert caught.value.state in {"identity_mismatch", "needs_login"}


def test_fresh_login_does_not_treat_existing_self_200_as_a_completed_login(monkeypatch):
    instance, page = fresh_transport(monkeypatch)
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login("github")
    assert caught.value.state == "needs_login"
    assert page.controls[0]["clicks"] == 1


@pytest.mark.parametrize("callback_url,other_page", [
    ("https://other.example/api/oauth/github?code=fixture", None),
    (SITE.origin + "/api/user/self", None),
    (SITE.origin + "/api/oauth/github?code=fixture", FakePage()),
])
def test_fresh_login_ignores_other_origin_route_and_page_responses(monkeypatch, callback_url, other_page):
    instance, _ = fresh_transport(monkeypatch, callback={"success": True, "data": {"id": "7", "checked_in": True}},
                                  callback_url=callback_url, callback_page=other_page)
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login("github")
    assert caught.value.state == "needs_login"


def test_popup_login_callback_is_never_adopted(monkeypatch):
    instance, page = fresh_transport(monkeypatch)
    popup = FakePage(SITE.origin + "/oauth/github?code=" + SECRET)
    page.controls[0]["action"] = lambda: page.emit("popup", popup)
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login("github")
    assert caught.value.state == "needs_login"
    assert popup.closed


@contextmanager
def fixture_server(*, family="newapi", redirect=False, delay=0, html_challenge=False, retry_after=None,
                   native_jwt=None, foreign_origin=None, agent_flow=False):
    state = SimpleNamespace(calls=[], posts=0, authenticated=True, identity_redirect=redirect)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, payload, content_type="application/json", **headers):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            try:
                self.wfile.write(payload.encode())
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def do_GET(self):
            state.calls.append(("GET", self.path, self.headers.get("Authorization"),
                                self.headers.get("New-Api-User")))
            if agent_flow and self.path == "/api/user/logout":
                state.authenticated = False
                return self.send(200, '{"success":true}')
            if agent_flow and self.path.startswith("/api/oauth/github?"):
                state.authenticated = True
                return self.send(200, json.dumps({"success": True, "data": {"id": "7", "checked_in": True,
                                                                          "access_token": SECRET}}))
            if self.path in {"/console/personal", "/login"}:
                if agent_flow and self.path == "/login" and state.authenticated:
                    return self.send(302, "", Location="/console/personal")
                html = """<!doctype html><html><body>
                <div class="cf-turnstile" data-sitekey="fixture-sitekey" data-action="checkin"></div>
                <script>
                localStorage.setItem('auth_token', 'synthetic-browser-token');
                localStorage.setItem('user', JSON.stringify({id: '7'}));
                localStorage.setItem('irrelevant_private_key', 'must-not-read');
                window.storageReads = [];
                const getItem = Storage.prototype.getItem;
                Storage.prototype.getItem = function(key) {window.storageReads.push(key);return getItem.call(this,key)};
                fetch('/api/user/checkin', {method:'POST'}).catch(() => {});
                </script></body></html>"""
                if agent_flow and self.path == "/login":
                    button = """<button onclick="fetch('/api/oauth/github?code=synthetic').then(r=>r.json())
                    .then(()=>{location.href='/console/personal'})">GitHub</button>"""
                    if agent_flow == "xhr":
                        button = """<button onclick="const r=new XMLHttpRequest();
                        r.open('GET','/api/oauth/github?code=synthetic');
                        r.onload=()=>{location.href='/console/personal'};r.send()">GitHub</button>"""
                    html = html.replace("</body>", button + "</body>")
                if native_jwt:
                    script = r"""<script>
                    const nativeKind = FIXTURE_KIND;
                    const sendFixture = (url, token) => {
                        if (nativeKind === 'fetch')
                            return fetch(url, {headers:{Authorization:'Bearer '+token}}).catch(() => {});
                        return new Promise(resolve => {
                            const request = new XMLHttpRequest();
                            request.open('GET', url);
                            request.setRequestHeader('Authorization', 'Bearer '+token);
                            request.onloadend = resolve;
                            request.send();
                        });
                    };
                    window.fixtureAuthReady = sendFixture('/api/user/self', 'synthetic-observed-jwt')
                      .then(() => sendFixture('/api/not-self', 'must-not-capture-unregistered'))
                      .then(() => FOREIGN_URL ? sendFixture(FOREIGN_URL, 'must-not-capture-foreign') : null);
                    </script>"""
                    script = script.replace("FIXTURE_KIND", json.dumps(native_jwt)).replace(
                        "FOREIGN_URL", json.dumps(foreign_origin + "/api/user/self" if foreign_origin else None)
                    )
                    html = html.replace("</body>", script + "</body>")
                return self.send(200, html, "text/html")
            if self.path.startswith("/api/user/self") or self.path.startswith("/api/v1/auth/me"):
                if agent_flow and not state.authenticated:
                    return self.send(401, '{"success":false}')
                if html_challenge:
                    return self.send(403, "<html>cf-chl-fixture " + SECRET + "</html>", "text/html")
                if retry_after:
                    return self.send(429, '{"success":false}', **{"Retry-After": retry_after})
                if state.identity_redirect:
                    target = state.identity_redirect if isinstance(state.identity_redirect, str) else "/collector"
                    return self.send(302, "", Location=target)
                if delay:
                    time.sleep(delay)
                payload = {"data": {"id": "7", "access_token": SECRET}}
                payload.update({"code": 0} if family in {"sub2api", "sidrune"} else {"success": True})
                return self.send(200, json.dumps(payload))
            if self.path == "/api/status":
                return self.send(200, json.dumps({"success": True, "data": {"turnstile_check": False}}))
            self.send(404, "{}")

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            state.posts += 1
            state.calls.append(("POST", self.path, self.headers.get("Authorization"),
                                self.headers.get("New-Api-User")))
            self.send(200, json.dumps({"success": True, "data": {"id": "7", "checked_in": True}}))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:" + str(server.server_port), state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.mark.parametrize("family", ["newapi", "sub2api", "sidrune"])
def test_real_chromium_loopback_scoped_headers_no_export_and_no_automatic_post(tmp_path, family):
    module = browser_module()
    with fixture_server(family=family) as (origin, state):
        uses_jwt = family in {"sub2api", "sidrune"}
        site = replace(SITE, origin=origin, family=family,
                       user_path="/api/v1/auth/me" if uses_jwt else SITE.user_path)
        factory = module.BrowserFactory(tmp_path, allow_test_localhost=True)
        with factory.open(site) as instance:
            response = instance.request("GET", site.user_path,
                                        headers={"New-Api-User": "7"} if family == "newapi" else None)
            assert response.data["data"]["id"] == "7" and SECRET not in repr(response)
            assert state.posts == 0
            assert instance.page.evaluate("window.storageReads") == (["auth_token"] if uses_jwt else ["user"])
            assert state.calls[-1][2:4] == (("Bearer synthetic-browser-token", None) if uses_jwt
                                           else (None, "7"))
            assert instance.detect_challenge().sitekey == "fixture-sitekey"
            instance.request("POST", site.checkin_path, json_body={})
            assert state.posts == 1


def test_real_chromium_rejects_redirect_without_forwarding_credentials(tmp_path):
    with fixture_server(family="sub2api", redirect=True) as (origin, state):
        site = replace(SITE, origin=origin, family="sub2api")
        with browser_module().BrowserFactory(tmp_path, allow_test_localhost=True).open(site) as instance:
            with pytest.raises(CheckinError) as caught:
                instance.request("GET", site.user_path)
            assert str(caught.value) == "Browser request failed"
            assert all(call[1] != "/collector" for call in state.calls)


def test_real_chromium_request_abort_has_a_bounded_timeout(tmp_path):
    with fixture_server(delay=0.3) as (origin, state):
        with browser_module().BrowserFactory(tmp_path, allow_test_localhost=True).open(replace(SITE, origin=origin)) as instance:
            instance._request_timeout_ms = 30
            started = time.monotonic()
            with pytest.raises(CheckinError) as caught:
                instance.request("GET", SITE.user_path)
            assert str(caught.value) == "Browser request timed out"
            assert time.monotonic() - started < 2
            assert sum(call[1] == SITE.user_path for call in state.calls) == 1


@pytest.mark.parametrize("path", ["/login", "/api/oauth/github?code=synthetic", "/api/oauth/linuxdo?code=synthetic"])
def test_read_only_open_cannot_start_login_or_oauth_callbacks(path):
    page = FakePage()
    transport(page=page)
    route = FakeRoute(FakeRequest(page, SITE.origin + path, navigation=path == "/login"))
    page.routes[0](route)
    assert route.action == "abort"


@pytest.mark.parametrize("body", [{"transfer": 1000}, {"password": SECRET}, {"turnstile_token": True}])
def test_post_body_accepts_only_registered_checkin_fields(body):
    page = FakePage()
    with pytest.raises(ValueError):
        transport(page=page).request("POST", SITE.checkin_path, json_body=body)
    assert not page.evaluations


def test_unconsumed_request_grant_cannot_report_a_fabricated_network_success():
    page = FakePage()
    page.evaluate = lambda *args: page.result
    with pytest.raises(CheckinError) as caught:
        transport(page=page).request("POST", SITE.checkin_path, json_body={})
    assert str(caught.value) == "Browser request was not dispatched"


def test_login_identity_fetch_timeout_does_not_exceed_remaining_login_budget(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    assert browser_module().BrowserFactory(tmp_path).login(SITE, timeout=1).uid == "7"
    page = runtime.contexts[0].pages[-1]
    assert 0 < page.evaluations[0][1]["timeout"] <= 1000


def test_safe_cloudflare_challenge_header_survives_without_returning_html():
    page = FakePage(result={"status": 403, "content_type": "text/html", "data": SECRET,
                           "headers": {"CF-Mitigated": "challenge", "Set-Cookie": SECRET}})
    response = transport(page=page).request("GET", SITE.user_path)
    assert response.data is None
    assert response.headers == {"cf-mitigated": "challenge"}


def test_callback_evidence_is_single_use_per_transport(monkeypatch):
    instance, _ = fresh_transport(monkeypatch, callback={"success": True, "data": {"id": "7", "checked_in": True}})
    assert instance.fresh_login("github").data["data"]["checked_in"] is True
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login("github")
    assert caught.value.state == "needs_login"


def test_failed_cleanup_is_safe_and_cannot_start_a_second_profile(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    factory = browser_module().BrowserFactory(tmp_path)

    def close_failure():
        raise RuntimeError("session?token=" + SECRET)

    with pytest.raises(CheckinError) as caught:
        with factory.open(SITE):
            runtime.contexts[0].close = close_failure
    assert str(caught.value) == "Dedicated browser did not close safely"
    assert runtime.stops == 1
    with pytest.raises(CheckinError):
        with factory.open(SITE):
            pass
    assert len(runtime.launches) == 1


@pytest.mark.parametrize("value,expected", [
    ("Fri, 30 Oct 2026 08:30:00 GMT", "Fri, 30 Oct 2026 08:30:00 GMT"),
    ("Fri, 99 Oct 2026 08:30:00 GMT", None),
    ("https://fixture.example/?token=" + SECRET, None),
    ("Fri, 30 Oct 2026 08:30:00 GMT\r\nX-Secret: " + SECRET, None),
])
def test_retry_after_http_dates_are_validated_and_canonicalized(value, expected):
    page = FakePage(result={"status": 429, "data": {}, "content_type": "application/json",
                           "headers": {"Retry-After": value}})
    response = transport(page=page).request("GET", SITE.user_path)
    assert response.headers == ({"retry-after": expected} if expected else {})
    assert SECRET not in repr(response)


def test_real_chromium_marks_html_challenge_without_returning_body(tmp_path):
    with fixture_server(html_challenge=True) as (origin, _):
        with browser_module().BrowserFactory(tmp_path, allow_test_localhost=True).open(replace(SITE, origin=origin)) as instance:
            response = instance.request("GET", SITE.user_path)
            assert response.status == 403 and response.data is None
            assert response.headers == {"cf-mitigated": "challenge"}
            assert SECRET not in repr(response)


def test_real_chromium_preserves_only_safe_retry_after_http_date(tmp_path):
    value = "Fri, 30 Oct 2026 08:30:00 GMT"
    with fixture_server(retry_after=value) as (origin, _):
        with browser_module().BrowserFactory(tmp_path, allow_test_localhost=True).open(replace(SITE, origin=origin)) as instance:
            response = instance.request("GET", SITE.user_path)
            assert response.status == 429
            assert response.headers == {"retry-after": value}


@pytest.mark.parametrize("kind", ["fetch", "xhr"])
def test_real_chromium_reuses_only_original_site_identity_get_bearer_inside_page(tmp_path, kind):
    with fixture_server() as (foreign, _):
        with fixture_server(native_jwt=kind, foreign_origin=foreign) as (origin, state):
            site = replace(SITE, origin=origin)
            with browser_module().BrowserFactory(tmp_path, allow_test_localhost=True).open(site) as instance:
                assert instance.page.evaluate("window.fixtureAuthReady.then(() => true)") is True
                response = instance.request("GET", site.user_path)
                assert response.data["data"]["id"] == "7"
                assert state.calls[-1][2] == "Bearer synthetic-observed-jwt"
                assert "synthetic-observed-jwt" not in repr(response)
                assert instance.page.evaluate("window.storageReads") == ["user"]
                response = instance.request("POST", site.checkin_path, json_body={})
                assert state.calls[-1][2] == "Bearer synthetic-observed-jwt"
                assert "synthetic-observed-jwt" not in repr(response)
                assert state.posts == 1


def test_agentrouter_logout_is_not_a_public_transport_or_background_route():
    page = FakePage()
    instance = transport(AGENT_SITE, page)
    with pytest.raises(ValueError):
        instance.request("GET", "/api/user/logout")
    for interactive in (False, True):
        instance._login_mode = interactive
        route = FakeRoute(FakeRequest(page, SITE.origin + "/api/user/logout"))
        page.routes[0](route)
        assert route.action == "abort"


def test_fresh_login_logs_out_before_spa_login_route_and_does_not_clear_other_state(monkeypatch):
    instance, page = fresh_transport(monkeypatch, callback={"success": True, "data": {"id": "7", "checked_in": True}})
    events = []
    state = {"authenticated": True}
    original_evaluate = page.evaluate

    def evaluate(source, payload):
        if payload.get("path") == "/api/user/logout":
            events.append("logout")
            state["authenticated"] = False
        if payload.get("operation") == "clear_auth_state":
            events.append("clear-auth-display")
            assert "removeItem('user')" in source
            assert ".clear(" not in source and "cookie" not in source
        return original_evaluate(source, payload)

    def navigate(loaded):
        events.append("login-page")
        if state["authenticated"]:
            loaded.url = SITE.origin + SITE.page_path

    page.evaluate, page.goto_hook = evaluate, navigate
    assert instance.fresh_login("github").data["data"]["checked_in"] is True
    assert events == ["logout", "clear-auth-display", "login-page"]


@pytest.mark.parametrize("logout_response", [
    {"status": 200, "content_type": "application/json", "data": {"success": False}},
    {"status": 401, "content_type": "text/html", "data": "login " + SECRET},
    {"status": 500, "content_type": "application/json", "data": {"success": True}},
    {"error": "timeout"},
])
def test_unconfirmed_agentrouter_logout_never_opens_authorization(monkeypatch, logout_response):
    instance, page = fresh_transport(monkeypatch, callback={"success": True, "data": {"id": "7", "checked_in": True}})
    original_evaluate = page.evaluate

    def evaluate(source, payload):
        if payload.get("path") == "/api/user/logout":
            original_evaluate(source, payload)
            return logout_response
        return original_evaluate(source, payload)

    page.evaluate = evaluate
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login("github")
    assert caught.value.state == "needs_login"
    assert not page.navigations and not page.controls[0].get("clicks")
    assert SECRET not in str(caught.value)


def test_agentrouter_401_json_confirms_logged_out_before_fresh_callback(monkeypatch):
    instance, page = fresh_transport(monkeypatch, callback={"success": True, "data": {"id": "7", "checked_in": True}})
    original_evaluate = page.evaluate

    def evaluate(source, payload):
        if payload.get("path") == "/api/user/logout":
            original_evaluate(source, payload)
            return {"status": 401, "content_type": "application/json", "data": {"success": False}}
        return original_evaluate(source, payload)

    page.evaluate = evaluate
    assert instance.fresh_login("github").data["data"]["checked_in"] is True
    assert sum(payload.get("path") == "/api/user/logout" for _, payload in page.evaluations) == 1


def test_agentrouter_dated_log_query_is_registered():
    path = "/api/log/self?type=4&p=0&page_size=20&start_timestamp=1793289600&end_timestamp=1793375999"
    assert transport(AGENT_SITE).request("GET", path).status == 200


@pytest.mark.parametrize("start,end", [
    ("1793289600", "1793389600"),
    ("1793389600", "1793289600"),
    ("0", "86399"),
    ("bad", "1793375999"),
    ("1793289600", "1793375999.0"),
])
def test_agentrouter_log_query_rejects_unbounded_or_invalid_dates(start, end):
    path = f"/api/log/self?type=4&p=0&page_size=20&start_timestamp={start}&end_timestamp={end}"
    with pytest.raises(ValueError):
        transport(AGENT_SITE).request("GET", path)


def test_fresh_callback_is_rejected_if_server_identity_changes_after_login(monkeypatch):
    instance, page = fresh_transport(monkeypatch, callback={"success": True, "data": {"id": "7", "checked_in": True}})
    callback = page.controls[0]["action"]

    def change_account():
        callback()
        page.result["data"]["data"]["id"] = "8"

    page.controls[0]["action"] = change_account
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login("github")
    assert caught.value.state == "identity_mismatch"


def test_real_chromium_jwt_request_never_follows_cross_origin_redirect(tmp_path):
    with fixture_server() as (foreign, foreign_state):
        with fixture_server(native_jwt="fetch") as (origin, state):
            with browser_module().BrowserFactory(tmp_path, allow_test_localhost=True).open(replace(SITE, origin=origin)) as instance:
                assert instance.page.evaluate("window.fixtureAuthReady.then(() => true)") is True
                state.identity_redirect = foreign + "/collector"
                with pytest.raises(CheckinError):
                    instance.request("GET", SITE.user_path)
                assert not foreign_state.calls


@pytest.mark.parametrize("kind", ["fetch", "xhr"])
def test_real_chromium_agentrouter_fresh_flow_logs_out_before_login_without_clearing_profile(tmp_path, monkeypatch, kind):
    def evicted_body(self):
        raise RuntimeError("Synthetic body eviction during navigation")

    monkeypatch.setattr(Response, "body", evicted_body)
    with fixture_server(agent_flow=kind) as (origin, state):
        site = replace(AGENT_SITE, origin=origin)
        with browser_module().BrowserFactory(tmp_path, allow_test_localhost=True).open(site) as instance:
            instance.page.evaluate("""() => {
                localStorage.setItem('storageSentinel', 'keep');
                sessionStorage.setItem('storageSentinel', 'keep');
                document.cookie = 'cf_clearance=fixture; path=/';
            }""")
            response = instance.fresh_login("github")
            assert response.data["data"] == {"id": "7", "checked_in": True}
            assert SECRET not in repr(response)
            paths = [call[1] for call in state.calls]
            assert paths.index("/api/user/logout") < paths.index("/login") < paths.index("/api/oauth/github?code=synthetic")
            assert instance.page.evaluate("""() => localStorage.getItem('storageSentinel') === 'keep' &&
                sessionStorage.getItem('storageSentinel') === 'keep' && document.cookie.includes('cf_clearance=fixture')""")
            assert instance.page.evaluate("""() => sessionStorage.getItem('__dailyCheckinFreshAttempt') === null &&
                sessionStorage.getItem('__dailyCheckinFreshEvidence') === null""")
            assert state.posts == 0
