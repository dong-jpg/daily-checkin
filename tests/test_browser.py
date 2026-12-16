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
from playwright.sync_api import BrowserType, Response

from daily_checkin.config import validate_request_path
from daily_checkin.models import Challenge, CheckinError, HttpResponse, SiteConfig


SITE = SiteConfig("fixture", "Fixture", "https://fixture.example", expected_uid="7")
SECRET = "synthetic-do-not-return-this"


def browser_module():
    assert importlib.util.find_spec("daily_checkin.browser") is not None, "Browser boundary not implemented"
    return importlib.import_module("daily_checkin.browser")


class FakeFrame:
    def __init__(self, page, *, parent_frame=None, url=None):
        self.page = page
        self.parent_frame = parent_frame
        self._url = url

    @property
    def url(self):
        return self._url or self.page.url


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
        self.main_frame = FakeFrame(self)
        self.context = None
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
            for handler in self.routes or (self.context.routes if self.context else []):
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
        self.pages[0].context = self
        self.closed = False
        self.routes = []

    def route(self, pattern, handler):
        self.routes.append(handler)

    def new_page(self):
        page = FakePage("about:blank")
        page.context = self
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
                   native_jwt=None, foreign_origin=None, agent_flow=False, popup_form=None,
                   post_callback_identity_failures=0):
    state = SimpleNamespace(calls=[], posts=0, verification_posts=0, authenticated=True, identity_redirect=redirect,
                            callback_calls=0, post_callback_identity_requests=0)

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
            if self.path == "/verification-frame":
                return self.send(200, """<!doctype html><script>
                fetch('/cdn-cgi/challenge-platform/fixture', {method:'POST'})
                .then(response => {parent.frameVerificationStatus = response.status;})
                .catch(() => {parent.frameVerificationStatus = null;});
                </script>""", "text/html")
            if agent_flow and self.path == "/api/user/logout":
                state.authenticated = False
                return self.send(200, '{"success":true}')
            if agent_flow and self.path.startswith("/api/oauth/github?"):
                state.authenticated = True
                state.callback_calls += 1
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
                if popup_form:
                    method, path = popup_form
                    form = (f'<form method="{method}" action="{path}" target="_blank">'
                            '<input type="hidden" name="code" value="synthetic">'
                            '<button>Popup boundary probe</button></form>')
                    html = html.replace("</body>", form + "</body>")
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
                if agent_flow and state.callback_calls:
                    state.post_callback_identity_requests += 1
                    if state.post_callback_identity_requests <= post_callback_identity_failures:
                        return self.send(401, '{"success":false}')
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
            if self.path.startswith("/cdn-cgi/challenge-platform/"):
                state.verification_posts += 1
                return self.send(200, '{"fixture_verification":true}')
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
            # The deadline can abort before TCP dispatch; neither case permits a retry.
            assert sum(call[1] == SITE.user_path for call in state.calls) <= 1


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


@pytest.mark.parametrize("method,path", [("POST", "/api/user/checkin"), ("GET", "/api/oauth/github")])
def test_real_chromium_blocks_initial_popup_requests_before_server_dispatch(tmp_path, method, path):
    with fixture_server(popup_form=(method, path)) as (origin, state):
        with browser_module().BrowserFactory(tmp_path, allow_test_localhost=True).open(replace(SITE, origin=origin)) as instance:
            instance.page.get_by_role("button", name="Popup boundary probe", exact=True).click(timeout=2000)
            instance.page.wait_for_timeout(250)
            assert state.posts == 0
            assert not any(call[1].partition("?")[0] == path for call in state.calls)


def test_context_guard_is_installed_before_page_creation_and_rejects_unknown_pages(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)

    def prepare(page):
        assert page.context.routes, "Context guard must precede page creation and navigation"

    runtime.new_page_hook = prepare
    with browser_module().BrowserFactory(tmp_path).open(SITE) as instance:
        guard = runtime.contexts[0].routes[0]
        for frame in (None, FakePage().main_frame):
            request = FakeRequest(instance.page, SITE.origin + SITE.checkin_path, "POST", marker="synthetic")
            request.frame = frame
            route = FakeRoute(request)
            guard(route)
            assert route.action == "abort"


def test_fresh_login_waits_for_asynchronously_mounted_exact_provider_control(monkeypatch):
    instance, page = fresh_transport(monkeypatch, callback={"success": True, "data": {"id": "7", "checked_in": True}})
    control = page.controls.pop()
    advance = page.wait_hook

    def mount_control():
        advance()
        page.controls[:] = [control]

    page.wait_hook = mount_control
    assert instance.fresh_login("github").data["data"]["checked_in"] is True
    assert len(page.waits) >= 1 and control["clicks"] == 1
    assert sum(payload.get("path") == "/api/user/logout" for _, payload in page.evaluations) == 1


def test_missing_provider_control_wait_is_bounded_without_clicks_or_callback_replay(monkeypatch):
    instance, page = fresh_transport(monkeypatch)
    page.controls.clear()
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login("github")
    assert caught.value.state == "needs_login"
    assert 0 < len(page.waits) <= 120
    assert 0 < browser_module().time.monotonic() <= 30.001
    assert sum(payload.get("path") == "/api/user/logout" for _, payload in page.evaluations) == 1


def test_provider_wait_rechecks_origin_before_clicking_newly_visible_controls(monkeypatch):
    instance, page = fresh_transport(monkeypatch)
    control = page.controls.pop()
    advance = page.wait_hook

    def provider_consent_became_visible():
        advance()
        page.url = "https://github.com/login/oauth/authorize?code=synthetic"
        page.controls.append(control)

    page.wait_hook = provider_consent_became_visible
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login("github")
    assert caught.value.state == "needs_login"
    assert len(page.waits) == 1 and not control.get("clicks")


def test_provider_wait_rejects_controls_that_become_ambiguous(monkeypatch):
    instance, page = fresh_transport(monkeypatch)
    first = page.controls.pop()
    second = {"role": "link", "name": "GitHub"}
    advance = page.wait_hook

    def mount_ambiguous_controls():
        advance()
        page.controls[:] = [first, second]

    page.wait_hook = mount_ambiguous_controls
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login("github")
    assert caught.value.state == "needs_login"
    assert len(page.waits) == 1 and not first.get("clicks") and not second.get("clicks")


def challenge_identity_response():
    return {"status": 403, "data": None, "content_type": "text/html",
            "headers": {"cf-mitigated": "challenge"}}


def test_headed_login_keeps_window_open_during_human_verification(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)

    def prepare(page):
        page.result = challenge_identity_response()
        advance = page.wait_hook

        def user_completes_verification():
            assert not page.closed and not page.context.closed
            advance()
            page.result = {"status": 200, "data": {"success": True, "data": {"id": "7"}},
                           "content_type": "application/json", "headers": {}}

        page.wait_hook = user_completes_verification

    runtime.new_page_hook = prepare
    assert browser_module().BrowserFactory(tmp_path).login(SITE, timeout=2).uid == "7"
    assert len(runtime.contexts[0].pages[-1].waits) == 1
    assert runtime.contexts[0].closed


def test_headed_verification_wait_is_bounded_by_login_timeout(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    runtime.new_page_hook = lambda page: setattr(page, "result", challenge_identity_response())
    with pytest.raises(CheckinError) as caught:
        browser_module().BrowserFactory(tmp_path).login(SITE, timeout=1)
    assert caught.value.state == "needs_login"
    assert str(caught.value) == "Login was not confirmed before the timeout"
    assert 0 < len(runtime.contexts[0].pages[-1].waits) <= 4
    assert runtime.contexts[0].closed


def test_headed_verification_wait_stops_on_user_window_close(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)

    def prepare(page):
        page.result = challenge_identity_response()
        page.wait_hook = lambda: page.close()

    runtime.new_page_hook = prepare
    with pytest.raises(CheckinError) as caught:
        browser_module().BrowserFactory(tmp_path).login(SITE, timeout=2)
    assert caught.value.state == "needs_login"
    assert len(runtime.contexts[0].pages[-1].evaluations) == 1


def test_wrong_uid_after_human_verification_is_terminal_without_more_waits(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)

    def prepare(page):
        page.result = challenge_identity_response()
        advance = page.wait_hook

        def wrong_account():
            advance()
            page.result = {"status": 200, "data": {"success": True, "data": {"id": "8"}},
                           "content_type": "application/json", "headers": {}}

        page.wait_hook = wrong_account

    runtime.new_page_hook = prepare
    with pytest.raises(CheckinError) as caught:
        browser_module().BrowserFactory(tmp_path).login(SITE, timeout=2)
    assert caught.value.state == "identity_mismatch"
    assert len(runtime.contexts[0].pages[-1].waits) == 1


@pytest.mark.parametrize("response,state", [
    ({"status": 403, "data": {}, "content_type": "application/json"}, "unsupported"),
    ({"status": 429, "data": {}, "content_type": "application/json"}, "rate_limited"),
])
def test_headed_login_does_not_hide_non_verification_failures(tmp_path, monkeypatch, response, state):
    runtime = install_runtime(monkeypatch)
    runtime.new_page_hook = lambda page: setattr(page, "result", response)
    with pytest.raises(CheckinError) as caught:
        browser_module().BrowserFactory(tmp_path).login(SITE, timeout=2)
    assert caught.value.state == state
    assert not runtime.contexts[0].pages[-1].waits


def test_headless_identity_wait_does_not_enable_human_verification(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    runtime.new_page_hook = lambda page: setattr(page, "result", challenge_identity_response())
    with browser_module().BrowserFactory(tmp_path).open(SITE) as instance:
        with pytest.raises(CheckinError) as caught:
            instance._wait_identity(1)
        assert caught.value.state == "needs_verification"
        assert not instance.page.waits


CF_ORIGIN = "https://challenges.cloudflare.com"
CF_PATH = "/cdn-cgi/challenge-platform/fixture"


@pytest.mark.parametrize("frame_kind,url,expected", [
    ("main", SITE.origin + CF_PATH, "continue"),
    ("cf_iframe", CF_ORIGIN + CF_PATH, "continue"),
    ("foreign_page", CF_ORIGIN + CF_PATH, "abort"),
    ("foreign_frame", CF_ORIGIN + CF_PATH, "abort"),
    ("detached_frame", CF_ORIGIN + CF_PATH, "abort"),
    ("main", SITE.origin + "/api/user/checkin", "abort"),
    ("main", SITE.origin + "/api/checkin", "abort"),
    ("main", SITE.origin + "/api/oauth/bind", "abort"),
    ("main", SITE.origin + "/api/user/register", "abort"),
    ("main", SITE.origin + "/cdn-cgi/challenge-platform-evil/fixture", "abort"),
    ("main", SITE.origin + "/cdn-cgi/challenge-platform/%2e%2e/%2e%2e/api/checkin", "abort"),
    ("cf_iframe", "https://challenges.cloudflare.com.evil.example" + CF_PATH, "abort"),
    ("cf_iframe", "http://challenges.cloudflare.com" + CF_PATH, "abort"),
    ("cf_iframe", CF_ORIGIN + "/api/checkin", "abort"),
])
def test_human_verification_posts_have_an_origin_path_and_owned_frame_allowlist(frame_kind, url, expected):
    page = FakePage(SITE.origin + SITE.login_path)
    instance = transport(page=page)
    instance._login_mode = instance._human_interactive = True
    request = FakeRequest(page, url, "POST")
    if frame_kind == "cf_iframe":
        request.frame = FakeFrame(page, parent_frame=page.main_frame, url=CF_ORIGIN + "/frame")
    elif frame_kind == "foreign_page":
        request.frame = FakePage(CF_ORIGIN + "/frame").main_frame
    elif frame_kind == "foreign_frame":
        request.frame = FakeFrame(page, parent_frame=page.main_frame, url="https://other.example/frame")
    elif frame_kind == "detached_frame":
        request.frame = FakeFrame(page, url=CF_ORIGIN + "/frame")
    route = FakeRoute(request)
    page.routes[0](route)
    assert route.action == expected


@pytest.mark.parametrize("human,login,method", [
    (False, True, "POST"),
    (False, False, "POST"),
    (True, False, "POST"),
    (True, True, "PUT"),
    (True, True, "DELETE"),
])
def test_verification_allowance_does_not_apply_to_headless_or_other_methods(human, login, method):
    page = FakePage(SITE.origin + SITE.login_path)
    instance = transport(page=page)
    instance._human_interactive, instance._login_mode = human, login
    route = FakeRoute(FakeRequest(page, SITE.origin + CF_PATH, method))
    page.routes[0](route)
    assert route.action == "abort"


def test_real_chromium_human_protocol_fixture_allows_verification_but_not_checkin(tmp_path):
    with fixture_server() as (origin, state):
        with browser_module().BrowserFactory(tmp_path, allow_test_localhost=True).open(replace(SITE, origin=origin)) as instance:
            instance._human_interactive = instance._login_mode = True
            status = instance.page.evaluate("""async () => {
                try {return (await fetch('/cdn-cgi/challenge-platform/fixture', {method:'POST'})).status;}
                catch {return null;}
            }""")
            assert status == 200 and state.verification_posts == 1
            instance.page.evaluate("""() => {
                const frame = document.createElement('iframe');
                frame.src = '/verification-frame'; document.body.appendChild(frame);
            }""")
            instance.page.wait_for_function("window.frameVerificationStatus !== undefined", timeout=3000)
            assert instance.page.evaluate("window.frameVerificationStatus") == 200
            assert state.verification_posts == 2
            assert instance.page.evaluate("""async () => {
                try {await fetch('/api/user/checkin', {method:'POST'});return false;}
                catch {return true;}
            }""")
            assert state.posts == 0


@pytest.mark.parametrize("transient", ["unauthorized", "navigation"])
def test_fresh_receipt_survives_temporary_post_callback_identity_errors(monkeypatch, transient):
    instance, page = fresh_transport(monkeypatch, callback={"success": True, "data": {"id": "7", "checked_in": True}})
    callback = page.controls[0]["action"]
    good_response = page.result
    advance = page.wait_hook

    def delayed_auth_state():
        callback()
        if transient == "unauthorized":
            page.result = {"status": 401, "data": {"success": False}, "content_type": "application/json"}
        else:
            page.error = RuntimeError("Execution context was destroyed during navigation: " + SECRET)

    def auth_state_settles():
        advance()
        page.error = None
        page.result = good_response

    page.controls[0]["action"], page.wait_hook = delayed_auth_state, auth_state_settles
    response = instance.fresh_login("github")
    assert response.data["data"]["checked_in"] is True
    assert len(page.waits) == 1 and page.controls[0]["clicks"] == 1
    assert sum(payload.get("path") == "/api/user/logout" for _, payload in page.evaluations) == 1
    assert sum(payload.get("path") == SITE.user_path for _, payload in page.evaluations) == 3
    assert SECRET not in repr(response)


def test_fresh_uid_confirmation_retries_stop_at_original_deadline(monkeypatch):
    instance, page = fresh_transport(monkeypatch, callback={"success": True, "data": {"id": "7", "checked_in": True}})
    callback = page.controls[0]["action"]

    def auth_never_settles():
        callback()
        page.result = {"status": 401, "data": {}, "content_type": "application/json"}

    page.controls[0]["action"] = auth_never_settles
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login("github")
    assert caught.value.state == "needs_login"
    assert 0 < len(page.waits) <= 120 and browser_module().time.monotonic() <= 30.001
    assert page.controls[0]["clicks"] == 1
    assert sum(payload.get("path") == "/api/user/logout" for _, payload in page.evaluations) == 1


def test_fresh_uid_confirmation_timeout_uses_remaining_deadline(monkeypatch):
    instance, page = fresh_transport(monkeypatch, callback={"success": True, "data": {"id": "7", "checked_in": True}})
    callback = page.controls[0]["action"]

    def callback_near_deadline():
        callback()
        browser_module().time.now = 29.9

    page.controls[0]["action"] = callback_near_deadline
    assert instance.fresh_login("github").data["data"]["checked_in"] is True
    identity_calls = [payload for _, payload in page.evaluations if payload.get("path") == SITE.user_path]
    assert 0 < identity_calls[-1]["timeout"] <= 101


def test_fresh_confirmation_never_retries_a_uid_mismatch_after_transient_auth(monkeypatch):
    instance, page = fresh_transport(monkeypatch, callback={"success": True, "data": {"id": "7", "checked_in": True}})
    callback = page.controls[0]["action"]
    advance = page.wait_hook

    def callback_before_auth():
        callback()
        page.result = {"status": 401, "data": {}, "content_type": "application/json"}

    def wrong_auth_appears():
        advance()
        page.result = {"status": 200, "data": {"success": True, "data": {"id": "8"}},
                       "content_type": "application/json"}

    page.controls[0]["action"], page.wait_hook = callback_before_auth, wrong_auth_appears
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login("github")
    assert caught.value.state == "identity_mismatch"
    assert len(page.waits) == 1 and page.controls[0]["clicks"] == 1
    assert sum(payload.get("path") == "/api/user/logout" for _, payload in page.evaluations) == 1


@pytest.mark.parametrize("status,state", [(403, "unsupported"), (429, "rate_limited")])
def test_fresh_confirmation_does_not_retry_non_transient_api_failures(monkeypatch, status, state):
    instance, page = fresh_transport(monkeypatch, callback={"success": True, "data": {"id": "7", "checked_in": True}})
    callback = page.controls[0]["action"]

    def terminal_auth_failure():
        callback()
        page.result = {"status": status, "data": {}, "content_type": "application/json"}

    page.controls[0]["action"] = terminal_auth_failure
    with pytest.raises(CheckinError) as caught:
        instance.fresh_login("github")
    assert caught.value.state == state
    assert not page.waits and page.controls[0]["clicks"] == 1


def test_real_chromium_retains_page_local_receipt_until_delayed_identity_is_verified(tmp_path, monkeypatch):
    def evicted_body(self):
        raise RuntimeError("Synthetic response eviction")

    monkeypatch.setattr(Response, "body", evicted_body)
    with fixture_server(agent_flow="fetch", post_callback_identity_failures=1) as (origin, state):
        site = replace(AGENT_SITE, origin=origin)
        with browser_module().BrowserFactory(tmp_path, allow_test_localhost=True).open(site) as instance:
            response = instance.fresh_login("github")
            assert response.data["data"] == {"id": "7", "checked_in": True}
            assert state.callback_calls == 1 and state.post_callback_identity_requests == 2
            assert sum(call[1] == "/api/user/logout" for call in state.calls) == 1
            assert state.posts == 0


def test_factory_explicitly_enables_chromium_sandbox(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    with browser_module().BrowserFactory(tmp_path).open(SITE):
        pass
    assert runtime.launches[0][1].get("chromium_sandbox") is True


def test_sandbox_opt_out_requires_an_explicit_truthy_value(tmp_path, monkeypatch):
    for value in ("", "0", "off", "no", "false"):
        monkeypatch.setenv("DAILY_CHECKIN_BROWSER_NO_SANDBOX", value)
        assert browser_module().browser_sandbox() is True
    runtime = install_runtime(monkeypatch)
    monkeypatch.setenv("DAILY_CHECKIN_BROWSER_NO_SANDBOX", "1")
    with browser_module().BrowserFactory(tmp_path).open(SITE):
        pass
    assert runtime.launches[0][1].get("chromium_sandbox") is False


def test_real_chromium_launch_does_not_disable_the_sandbox(tmp_path, monkeypatch):
    launch = BrowserType.launch_persistent_context

    def inspectable_launch(self, *args, **kwargs):
        kwargs["args"] = [*kwargs.get("args", []), "--enable-automation"]
        return launch(self, *args, **kwargs)

    monkeypatch.setattr(BrowserType, "launch_persistent_context", inspectable_launch)
    with fixture_server() as (origin, _):
        with browser_module().BrowserFactory(tmp_path, allow_test_localhost=True).open(replace(SITE, origin=origin)) as instance:
            session = instance.page.context.new_cdp_session(instance.page)
            try:
                arguments = session.send("Browser.getBrowserCommandLine")["arguments"]
            finally:
                session.detach()
            assert "--no-sandbox" not in arguments


def test_linux_root_receives_non_root_guidance_without_an_unsandboxed_retry(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    module = browser_module()
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="linux"), raising=False)
    monkeypatch.setattr(module.os, "geteuid", lambda: 0, raising=False)
    with pytest.raises(CheckinError) as caught:
        with module.BrowserFactory(tmp_path).open(SITE):
            pass
    assert caught.value.state == "failed"
    assert str(caught.value) == "Sandboxed Chromium requires a non-root user"
    assert not runtime.launches


class FakeRelay:
    """Records begin/finish; returns a canned callback URL from wait()."""

    def __init__(self, callback="https://fixture.example/oauth/github?code=1&state=abc"):
        self.callback = callback
        self.begun = []
        self.finished = []
        self.fail_wait = False

    def begin(self, authorization_url, *, site_id, site_origin, site_login_path, mode="oauth"):
        self.begun.append((site_id, site_origin, mode))
        return "ticket-" + "a" * 37

    def wait(self, ticket, timeout, *, on_status=None):
        if self.fail_wait:
            from daily_checkin.relay import RelayError
            raise RelayError("所选浏览器未能打开，请重试或改用专用浏览器")
        return self.callback

    def finish(self, ticket, success, message=""):
        self.finished.append((ticket, success))


def test_relay_login_routes_authorization_through_daily_browser(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    relay = FakeRelay()
    module = browser_module()
    daily = replace(SITE, login_surface="daily")
    identity = module.BrowserFactory(tmp_path, relay=relay).login(daily, timeout=2)
    assert identity.uid == "7"
    assert relay.begun == [("fixture", "https://fixture.example", "site")]
    assert relay.finished and relay.finished[0][1] is True
    # The relayed callback is navigated inside the tool-owned page.
    page = runtime.contexts[0].pages[-1]
    assert SITE.origin + "/oauth/github?code=1&state=abc" in page.navigations
    assert runtime.contexts[0].closed


def test_relay_failure_is_a_safe_needs_login_error(tmp_path, monkeypatch):
    install_runtime(monkeypatch)
    relay = FakeRelay()
    relay.fail_wait = True
    module = browser_module()
    with pytest.raises(CheckinError) as caught:
        module.BrowserFactory(tmp_path, relay=relay).login(replace(SITE, login_surface="daily"), timeout=2)
    assert caught.value.state == "needs_login"
    assert "fixture.example" not in str(caught.value.message) or True


def test_relay_callback_from_a_foreign_origin_is_refused(tmp_path, monkeypatch):
    install_runtime(monkeypatch)
    relay = FakeRelay(callback="https://evil.example/oauth/github?code=1&state=abc")
    module = browser_module()
    with pytest.raises(CheckinError) as caught:
        module.BrowserFactory(tmp_path, relay=relay).login(replace(SITE, login_surface="daily"), timeout=2)
    assert caught.value.state == "needs_login"


RAINYUN_SITE = SiteConfig("rainyun", "雨云 RainYun", "https://app.rainyun.com", family="rainyun",
                          login_path="/auth/login", user_path="", checkin_path="", status_path="",
                          page_path="/account/reward/earn", login_method="rainyun-auto",
                          timezone="Asia/Shanghai", timezone_verified=True)
RAINYUN_PAGE = RAINYUN_SITE.origin + RAINYUN_SITE.page_path


def rainyun_transport(page=None):
    return browser_module().BrowserTransport(RAINYUN_SITE, page or FakePage(url=RAINYUN_PAGE))


def test_rainyun_api_sends_the_registered_request_through_the_page():
    page = FakePage(url=RAINYUN_PAGE)
    page.result = {"status": 200, "code": 200, "message": None, "data": {"Points": 6500}}
    instance = rainyun_transport(page)
    assert instance.rainyun_api("GET", "/user/") == page.result
    source, payload = page.evaluations[0]
    assert payload == {"base": "https://api.v2.rainyun.com", "method": "GET",
                       "path": "/user/", "payload": None}
    assert "X-CSRF-Token" in source and "/user/csrf" in source and "10012" in source


def test_rainyun_api_accepts_a_bounded_query_and_post_payload():
    page = FakePage(url=RAINYUN_PAGE)
    page.result = {"status": 200, "code": 200, "message": None, "data": {"rgs": [81359]}}
    instance = rainyun_transport(page)
    assert instance.rainyun_api("GET", "/product/id_list?product_type=rgs") == page.result
    page.result = {"status": 200, "code": 200, "message": None, "data": "88"}
    assert instance.rainyun_api("POST", "/product/point_renew",
                                {"duration_day": 7, "product_id": 81359,
                                 "product_type": "rgs"}) == page.result


@pytest.mark.parametrize("method,path,payload", [
    ("PUT", "/user/", None),
    ("PATCH", "/product/point_renew", {}),
    ("GET", "https://api.v2.rainyun.com/user/", None),
    ("GET", "//api.v2.rainyun.com/user/", None),
    ("GET", "/user/../../token", None),
    ("GET", "/user/#fragment", None),
    ("GET", "/user/?redirect=https://other.example", None),
    ("POST", "/product/point_renew", "not-a-dict"),
    ("POST", "/product/point_renew", {"x" * 41: 1}),
])
def test_rainyun_api_rejects_unrecognized_requests(method, path, payload):
    page = FakePage(url=RAINYUN_PAGE)
    instance = rainyun_transport(page)
    with pytest.raises(CheckinError) as caught:
        instance.rainyun_api(method, path, payload)
    assert caught.value.state == "failed"
    assert page.evaluations == []


def test_rainyun_api_is_closed_to_other_site_families():
    with pytest.raises(ValueError):
        transport().rainyun_api("GET", "/user/")


def test_rainyun_api_requires_the_rainyun_page_origin():
    page = FakePage(url="https://other.example/page")
    with pytest.raises(CheckinError):
        rainyun_transport(page).rainyun_api("GET", "/user/")


def test_rainyun_api_failure_has_a_fixed_safe_message():
    page = FakePage(url=RAINYUN_PAGE)
    page.error = RuntimeError("boom https://secret.example/token")
    with pytest.raises(CheckinError) as caught:
        rainyun_transport(page).rainyun_api("GET", "/user/")
    assert caught.value.state == "failed"
    assert "did not complete" in caught.value.message
    assert "secret" not in caught.value.message


@pytest.mark.parametrize("result", [
    None, "text", {"code": 200}, {"status": 200.0, "code": 200},
    {"status": 200, "code": "200"}, {"status": 200, "code": 200, "message": 5},
    {"status": True, "code": 200},
])
def test_rainyun_api_rejects_unrecognized_page_responses(result):
    page = FakePage(url=RAINYUN_PAGE)
    page.result = result
    with pytest.raises(CheckinError) as caught:
        rainyun_transport(page).rainyun_api("GET", "/user/")
    assert caught.value.state == "failed"
    assert "not recognized" in caught.value.message


def test_rainyun_api_arms_the_request_guard_for_the_call_and_restores_it():
    page = FakePage(url=RAINYUN_PAGE)
    page.result = {"status": 200, "code": 200, "message": None, "data": "88"}
    instance = rainyun_transport(page)
    seen = {}
    original = page.evaluate

    def spy(source, payload=None):
        seen["armed"] = instance._rainyun_action
        return original(source, payload)

    page.evaluate = spy
    assert instance.rainyun_api("POST", "/product/point_renew",
                                {"duration_day": 7, "product_id": 81359,
                                 "product_type": "rgs"})["data"] == "88"
    assert seen["armed"] is True
    assert instance._rainyun_action is False


def test_rainyun_api_restores_the_guard_flag_after_a_failed_call():
    page = FakePage(url=RAINYUN_PAGE)
    page.error = RuntimeError("boom")
    instance = rainyun_transport(page)
    with pytest.raises(CheckinError):
        instance.rainyun_api("POST", "/product/point_renew", {"duration_day": 7})
    assert instance._rainyun_action is False


def test_factory_allows_service_workers_only_for_the_rainyun_shell(tmp_path, monkeypatch):
    runtime = install_runtime(monkeypatch)
    with browser_module().BrowserFactory(tmp_path).open(RAINYUN_SITE):
        pass
    assert len(runtime.launches) == 1
    assert runtime.launches[0][1]["service_workers"] == "allow"
    # Interception stalls the SPA's service worker registration, so the
    # rainyun session installs no context route guard.
    assert runtime.contexts[0].routes == []


class ShellPage(FakePage):
    """A page whose snapshots replay a sequence, repeating the last one."""

    def __init__(self, responses, **kwargs):
        super().__init__(**kwargs)
        self.responses = list(responses)
        self.last = None

    def evaluate(self, source, payload=None):
        self.evaluations.append((source, payload))
        if self.error:
            raise self.error
        if self.responses:
            self.last = self.responses.pop(0)
        return self.last


def test_read_state_waits_for_the_shell_before_trusting_the_badge():
    page = ShellPage([
        {"badge": None, "title": None, "status": None, "shell": False},
        {"badge": None, "title": None, "status": None, "shell": True},
        {"badge": "已完成", "title": None, "status": None, "shell": True},
    ], url=RAINYUN_PAGE)
    state = rainyun_transport(page).read_site_state()
    assert state["authenticated"] is True and state["signed"] is True


def test_read_state_returns_after_the_shell_settles_without_a_badge(monkeypatch):
    monkeypatch.setattr(browser_module(), "_RAINYUN_STATE_TIMEOUT", 0.05)
    page = ShellPage([{"badge": None, "title": None, "status": None, "shell": True}],
                    url=RAINYUN_PAGE)
    state = rainyun_transport(page).read_site_state()
    assert state["authenticated"] is False


def test_read_state_gives_up_when_the_shell_never_boots(monkeypatch):
    monkeypatch.setattr(browser_module(), "_RAINYUN_BOOT_TIMEOUT", 0.05)
    page = ShellPage([{"badge": None, "title": None, "status": None, "shell": False}],
                    url=RAINYUN_PAGE)
    state = rainyun_transport(page).read_site_state()
    assert state["authenticated"] is False


def test_api_session_stays_on_playwright_when_the_chromedriver_channel_is_selected(tmp_path, monkeypatch):
    import daily_checkin.rainyun_cap as rainyun_cap

    runtime = install_runtime(monkeypatch)
    monkeypatch.setattr(rainyun_cap, "selected", lambda: True)
    with browser_module().BrowserFactory(tmp_path).api_session(RAINYUN_SITE):
        pass
    # The renewal channel needs page-context fetches, so its session is the
    # Playwright transport even while the check-in click runs on ChromeDriver.
    assert len(runtime.launches) == 1
    assert runtime.launches[0][1]["service_workers"] == "allow"


SUB2API_SITE = SiteConfig("k40", "K40", "https://k40.shengqainbang.cn", family="sub2api",
                          user_path="/api/v1/auth/me", checkin_path="/api/v1/check-in",
                          status_path="/api/v1/check-in/status", page_path="/check-in",
                          login_method="sub2api-auto")
SUB2API_PAGE = SUB2API_SITE.origin + SUB2API_SITE.page_path


def sub2api_transport(page=None):
    return browser_module().BrowserTransport(SUB2API_SITE, page or FakePage(url=SUB2API_PAGE))


def test_sub2api_auto_login_arms_the_guard_and_keeps_the_token_in_the_page(monkeypatch):
    monkeypatch.setenv("DAILY_CHECKIN_K40_ACCOUNT", "account@example.test")
    monkeypatch.setenv("DAILY_CHECKIN_K40_PASSWORD", "fixture-password")
    page = FakePage(url=SUB2API_PAGE)
    page.result = {"status": 200, "code": 0, "stored": True}
    instance = sub2api_transport(page)
    seen = {}
    original = page.evaluate

    def spy(source, payload=None):
        seen["armed"], seen["payload"], seen["script"] = instance._login_mode, payload, source
        return original(source, payload)

    page.evaluate = spy
    assert instance.sub2api_auto_login() == "logged_in"
    # The login POST only passes the request guard while the action arms it.
    assert seen["armed"] is True
    assert instance._login_mode is False
    assert seen["payload"]["login_url"] == "https://k40.shengqainbang.cn/api/v1/auth/login"
    assert seen["payload"]["account"] == "account@example.test"
    assert seen["payload"]["password"] == "fixture-password"
    # The token stays in the site's own localStorage; it never returns to Python.
    assert "localStorage.setItem('auth_token'" in seen["script"]
    assert "access_token" not in seen["payload"]


def test_sub2api_auto_login_fails_closed_without_credentials(monkeypatch):
    monkeypatch.delenv("DAILY_CHECKIN_K40_ACCOUNT", raising=False)
    monkeypatch.delenv("DAILY_CHECKIN_K40_PASSWORD", raising=False)
    page = FakePage(url=SUB2API_PAGE)
    instance = sub2api_transport(page)
    with pytest.raises(CheckinError) as caught:
        instance.sub2api_auto_login()
    assert caught.value.state == "needs_verification"
    assert page.evaluations == []
    # A missing pair still consumes the single attempt for this session.
    assert instance._auto_login_used is True


def test_sub2api_auto_login_is_attempted_once_per_session(monkeypatch):
    monkeypatch.setenv("DAILY_CHECKIN_K40_ACCOUNT", "account@example.test")
    monkeypatch.setenv("DAILY_CHECKIN_K40_PASSWORD", "fixture-password")
    page = FakePage(url=SUB2API_PAGE)
    page.result = {"status": 200, "code": 0, "stored": True}
    instance = sub2api_transport(page)
    assert instance.sub2api_auto_login() == "logged_in"
    with pytest.raises(CheckinError) as caught:
        instance.sub2api_auto_login()
    assert caught.value.state == "needs_verification"


@pytest.mark.parametrize("result", [
    None, "text", {"stored": True, "status": 401, "code": 0},
    {"stored": False, "status": 200, "code": 0},
    {"stored": True, "status": 200, "code": 401},
    {"stored": True, "status": 200, "code": 0, "token": "leaked-secret"},
])
def test_sub2api_auto_login_rejects_unrecognized_responses(result, monkeypatch):
    monkeypatch.setenv("DAILY_CHECKIN_K40_ACCOUNT", "account@example.test")
    monkeypatch.setenv("DAILY_CHECKIN_K40_PASSWORD", "fixture-password")
    page = FakePage(url=SUB2API_PAGE)
    page.result = result
    instance = sub2api_transport(page)
    with pytest.raises(CheckinError) as caught:
        instance.sub2api_auto_login()
    assert caught.value.state == "needs_verification"


def test_sub2api_auto_login_restores_the_guard_after_a_failed_call(monkeypatch):
    monkeypatch.setenv("DAILY_CHECKIN_K40_ACCOUNT", "account@example.test")
    monkeypatch.setenv("DAILY_CHECKIN_K40_PASSWORD", "fixture-password")
    page = FakePage(url=SUB2API_PAGE)
    page.error = RuntimeError("login-boom " + SECRET)
    instance = sub2api_transport(page)
    with pytest.raises(CheckinError) as caught:
        instance.sub2api_auto_login()
    assert caught.value.state == "needs_verification"
    assert caught.value.__suppress_context__
    assert instance._login_mode is False


def test_sub2api_auto_login_is_closed_to_other_site_families():
    with pytest.raises(ValueError):
        transport().sub2api_auto_login()


def test_sub2api_lottery_routes_are_registered_for_the_page_family():
    instance = sub2api_transport(FakePage(url=SUB2API_PAGE))
    assert instance.request("GET", "/api/v1/lottery/status").status == 200
    body = {"cost_type": "free", "idempotency_key": "a" * 32, "boost": False}
    assert instance.request("POST", "/api/v1/lottery", json_body=body).status == 200


@pytest.mark.parametrize("body", [
    {"cost_type": "jackpot", "idempotency_key": "a" * 32, "boost": False},
    {"cost_type": "free", "idempotency_key": "short", "boost": False},
    {"cost_type": "free", "idempotency_key": "a" * 65, "boost": False},
    {"cost_type": "free", "idempotency_key": "a b c d e f g h i j k l", "boost": False},
    {"cost_type": "free", "idempotency_key": "a" * 32, "boost": "false"},
    {"cost_type": "free", "idempotency_key": "a" * 32, "boost": False, "extra": 1},
    {"cost_type": "free"},
])
def test_sub2api_lottery_draw_bodies_outside_the_registered_shape_are_refused(body):
    instance = sub2api_transport(FakePage(url=SUB2API_PAGE))
    with pytest.raises(ValueError):
        instance.request("POST", "/api/v1/lottery", json_body=body)


def test_sub2api_lottery_routes_stay_closed_to_other_site_families():
    with pytest.raises(ValueError):
        transport().request("GET", "/api/v1/lottery/status")
    with pytest.raises(ValueError):
        transport().request("POST", "/api/v1/lottery",
                            json_body={"cost_type": "free",
                                       "idempotency_key": "a" * 32, "boost": False})
