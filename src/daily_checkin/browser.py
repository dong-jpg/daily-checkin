"""Tool-owned Chromium sessions and a narrowly scoped, credential-private transport."""

import json
import math
import os
import re
import secrets
import sys
import threading
import time
from contextlib import contextmanager, suppress
from datetime import date
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from .config import normalize_origin, validate_request_path, valid_uid
from .models import Challenge, CheckinError, HttpResponse, Identity, SiteConfig


_SECRET_FIELD = re.compile(r"token|secret|password|passwd|cookie|authorization|credential|api.?key", re.I)
_FAMILIES = {"newapi", "anyrouter", "sub2api", "sidrune", "welfare", "agentrouter"}
_MAX_BODY = 262144
_HTTP_DATE = re.compile(r"[A-Za-z]{3}, [0-9]{2} [A-Za-z]{3} [0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2} GMT")
_PROFILE_GUARD = threading.Lock()
_ACTIVE_PROFILES: set[Path] = set()
_PROVIDER_ORIGINS = {"https://github.com", "https://connect.linux.do", "https://linux.do"}
_CF_CHALLENGE_ORIGIN = "https://challenges.cloudflare.com"
_CF_CHALLENGE_PREFIX = "/cdn-cgi/challenge-platform/"
_LOGIN_POST_PATHS = {
    "/api/user/login", "/api/user/login/2fa", "/api/user/2fa/verify", "/api/v1/auth/login",
    "/api/v1/auth/2fa/verify", "/api/v1/auth/login/2fa", "/api/v1/auth/refresh",
}
_CHECKIN_PATHS = {
    "/api/user/checkin", "/api/user/sign_in", "/api/user/daily", "/api/checkin",
    "/api/v1/check-in", "/api/v1/welfare/checkin",
}
_LOGIN_EVIDENCE_FIELDS = {
    "id", "checked_in", "checkin_date", "check_in_date", "date", "day", "today", "created_at",
    "checkin_at", "quota_awarded",
}


_AUTH_OBSERVER = r"""(scope => {
    if (window.top !== window || location.origin !== scope.origin) return;
    let bearer = null;
    const attemptKey = '__dailyCheckinFreshAttempt', evidenceKey = '__dailyCheckinFreshEvidence';
    const freshAttempt = (method, raw, ownRequest) => {
        if (scope.family !== 'agentrouter' || ownRequest || String(method).toUpperCase() !== 'GET') return null;
        const url = new URL(raw, location.href);
        if (url.origin !== scope.origin || !/^\/api\/oauth\/(github|linuxdo)$/.test(url.pathname)) return null;
        const attempt = JSON.parse(sessionStorage.getItem(attemptKey) || 'null');
        return attempt && /^[A-Za-z0-9_-]{32}$/.test(attempt.nonce) && attempt.path === url.pathname ? attempt : null;
    };
    const safeEvidence = body => {
        if (!body || body.success !== true || !body.data || typeof body.data !== 'object') return {success: false};
        const data = body.data, projected = {};
        if (!(typeof data.id === 'string' || Number.isSafeInteger(data.id)) ||
            !/^[A-Za-z0-9_-]{1,100}$/.test(String(data.id))) return {success: false};
        projected.id = data.id;
        if ('checked_in' in data) {
            if (typeof data.checked_in !== 'boolean') return {success: false};
            projected.checked_in = data.checked_in;
        }
        for (const key of ['day', 'today', 'date', 'checkin_date', 'check_in_date']) {
            if (!(key in data)) continue;
            if (typeof data[key] !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(data[key])) return {success: false};
            projected[key] = data[key];
        }
        for (const key of ['created_at', 'checkin_at', 'quota_awarded']) {
            if (!(key in data)) continue;
            const value = data[key];
            if (typeof value === 'number' && Number.isFinite(value)) projected[key] = value;
            else if (key !== 'quota_awarded' && typeof value === 'string' && /^[0-9TZ:+. -]{10,40}$/.test(value))
                projected[key] = value;
            else return {success: false};
        }
        return {success: true, data: projected, message: body.message === 'bind' ? 'bind' : ''};
    };
    const remember = (attempt, body, status, responseUrl) => {
        const url = new URL(responseUrl, location.href);
        if (url.origin !== scope.origin || url.pathname !== attempt.path) return;
        sessionStorage.setItem(evidenceKey, JSON.stringify({nonce: attempt.nonce, status,
            body: status === 200 ? safeEvidence(body) : {success: false}}));
    };
    const isIdentity = raw => {
        const url = new URL(raw, location.href);
        if (url.origin !== scope.origin || url.pathname !== scope.user_path || url.hash ||
            url.username || url.password) return false;
        if (!url.search) return true;
        return scope.family === 'sub2api' && Array.from(url.searchParams).length === 1 &&
            url.searchParams.get('timezone') === scope.timezone;
    };
    const observe = (method, url, header, ownRequest) => {
        if (ownRequest || String(method).toUpperCase() !== 'GET' || !isIdentity(url)) return;
        bearer = typeof header === 'string' && /^Bearer [\x21-\x7e]{1,16384}$/.test(header) ? header : null;
    };
    Object.defineProperty(window, '__dailyCheckinApplyAuth', {value: headers => {
        if (location.origin === scope.origin && bearer) headers.authorization = bearer;
    }});
    Object.defineProperty(window, '__dailyCheckinResetAuth', {value: () => {bearer = null;}});
    const nativeFetch = window.fetch;
    window.fetch = function(input, init) {
        let attempt = null;
        try {
            const request = input instanceof Request ? input : null;
            const url = request ? request.url : String(input);
            const method = init && init.method || request && request.method || 'GET';
            const headers = new Headers(init && init.headers !== undefined ? init.headers : request ? request.headers : undefined);
            observe(method, url, headers.get('authorization'), headers.has('x-daily-checkin-request'));
            attempt = freshAttempt(method, url, headers.has('x-daily-checkin-request'));
        } catch {}
        const pending = nativeFetch.apply(this, arguments);
        if (!attempt) return pending;
        return pending.then(async response => {
            try {
                const mime = (response.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
                if (mime === 'application/json' && !response.redirected) {
                    const text = await response.clone().text();
                    if (text.length <= scope.max_body) remember(attempt, JSON.parse(text), response.status, response.url);
                }
            } catch {}
            return response;
        });
    };
    const records = new WeakMap();
    const xhr = XMLHttpRequest.prototype;
    const nativeOpen = xhr.open, nativeHeader = xhr.setRequestHeader, nativeSend = xhr.send;
    xhr.open = function(method, url) {
        const result = nativeOpen.apply(this, arguments);
        records.set(this, {method, url, header: null, own: false});
        this.addEventListener('readystatechange', () => {
            const record = records.get(this);
            if (this.readyState !== 4 || !record || !record.attempt || record.recorded) return;
            record.recorded = true;
            try {
                const mime = (this.getResponseHeader('content-type') || '').split(';')[0].trim().toLowerCase();
                if (mime !== 'application/json') return;
                const body = this.responseType === 'json' ? this.response :
                    (this.responseText.length <= scope.max_body ? JSON.parse(this.responseText) : null);
                remember(record.attempt, body, this.status, this.responseURL);
            } catch {}
        });
        return result;
    };
    xhr.setRequestHeader = function(name, value) {
        const result = nativeHeader.apply(this, arguments);
        try {
            const record = records.get(this);
            if (record && String(name).toLowerCase() === 'authorization')
                record.header = record.header === null ? String(value) : record.header + ', ' + value;
            if (record && String(name).toLowerCase() === 'x-daily-checkin-request') record.own = true;
        } catch {}
        return result;
    };
    xhr.send = function() {
        try {
            const record = records.get(this);
            if (record) {
                observe(record.method, record.url, record.header, record.own);
                record.attempt = freshAttempt(record.method, record.url, record.own);
            }
        } catch {}
        return nativeSend.apply(this, arguments);
    };
})(SCOPE_JSON);"""


_CLEAR_AUTH_DISPLAY = r"""(p) => {
    if (location.origin !== p.origin) return false;
    try {
        localStorage.removeItem('user');
        sessionStorage.removeItem('user');
        if (typeof window.__dailyCheckinResetAuth === 'function') window.__dailyCheckinResetAuth();
        return true;
    } catch {return false;}
}"""


_FRESH_EVIDENCE = r"""(p) => {
    if (location.origin !== p.origin) return null;
    const attemptKey = '__dailyCheckinFreshAttempt', evidenceKey = '__dailyCheckinFreshEvidence';
    try {
        if (p.operation === 'arm_fresh_evidence') {
            sessionStorage.removeItem(evidenceKey);
            sessionStorage.setItem(attemptKey, JSON.stringify({nonce: p.nonce, path: p.path}));
            return true;
        }
        if (p.operation === 'clear_fresh_evidence') {
            sessionStorage.removeItem(attemptKey); sessionStorage.removeItem(evidenceKey);
            return true;
        }
        const evidence = JSON.parse(sessionStorage.getItem(evidenceKey) || 'null');
        if (!evidence || evidence.nonce !== p.nonce) return null;
        sessionStorage.removeItem(evidenceKey);
        return evidence;
    } catch {return null;}
}"""


_WIDGET = r"""(p) => {
    if (location.origin !== p.origin) return null;
    const widgets = Array.from(document.querySelectorAll('.cf-turnstile[data-sitekey]'));
    if (widgets.length !== 1) return null;
    const widget = widgets[0];
    return {sitekey: widget.getAttribute('data-sitekey'), action: widget.getAttribute('data-action'),
            cdata: widget.getAttribute('data-cdata')};
}"""


_FETCH = r"""async (p) => {
    if (location.origin !== p.origin) return {error: 'origin'};
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), p.timeout);
    try {
        const headers = {...p.headers, Accept: 'application/json'};
        headers['X-Daily-Checkin-Request'] = p.request_nonce;
        const read = key => {try {return localStorage.getItem(key);} catch {return null;}};
        if (p.family === 'sub2api' || p.family === 'sidrune') {
            const token = read('auth_token');
            if (typeof token === 'string' && /^[\x21-\x7e]{1,16384}$/.test(token))
                headers.authorization = 'Bearer ' + token;
        } else {
            let user = null;
            try {user = JSON.parse(read('user') || 'null');} catch {}
            const uid = user && user.id;
            if ((typeof uid === 'string' || Number.isSafeInteger(uid)) &&
                /^[A-Za-z0-9_-]{1,100}$/.test(String(uid))) headers['new-api-user'] = String(uid);
        }
        if (typeof window.__dailyCheckinApplyAuth === 'function') window.__dailyCheckinApplyAuth(headers);
        if (p.body !== null) headers['Content-Type'] = 'application/json';
        const response = await fetch(p.path, {
            method: p.method, headers, credentials: 'same-origin', mode: 'same-origin',
            redirect: 'error', cache: 'no-store', referrerPolicy: 'no-referrer',
            body: p.body === null ? undefined : JSON.stringify(p.body), signal: controller.signal
        });
        const contentType = (response.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
        let data = null;
        let challenge = response.headers.get('cf-mitigated') === 'challenge';
        if (contentType === 'application/json' || contentType.endsWith('+json')) {
            const text = await response.text();
            if (text.length > p.max_body) return {error: 'response'};
            try {
                data = JSON.parse(text, (key, value) =>
                    /token|secret|password|passwd|cookie|authorization|credential|api.?key/i.test(key)
                    ? undefined : value);
            } catch {}
        } else if (contentType === 'text/html') {
            const text = (await response.text()).slice(0, p.max_body);
            challenge = challenge || /cf-chl-|cf-turnstile|challenge-platform/i.test(text);
        }
        const retry = response.headers.get('retry-after');
        const safeHeaders = retry && /^\d{1,10}$/.test(retry) ? {'retry-after': retry} : {};
        if (retry && /^[A-Za-z]{3}, \d{2} [A-Za-z]{3} \d{4} \d{2}:\d{2}:\d{2} GMT$/.test(retry)) {
            const parsed = new Date(retry);
            if (!Number.isNaN(parsed.getTime()) && parsed.toUTCString() === retry)
                safeHeaders['retry-after'] = parsed.toUTCString();
        }
        if (challenge) safeHeaders['cf-mitigated'] = 'challenge';
        return {status: response.status, data, content_type: contentType,
                headers: safeHeaders};
    } catch (error) {
        return {error: error && error.name === 'AbortError' ? 'timeout' : 'request'};
    } finally {clearTimeout(timer);}
}"""


def _origin(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if parsed.username is not None or parsed.password is not None:
            return ""
        return parsed.scheme + "://" + parsed.netloc
    except (ValueError, TypeError):
        return ""


def _validate_origin(origin: str, allow_test_localhost: bool) -> str:
    if allow_test_localhost:
        try:
            parsed = urlsplit(origin)
            if (parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and parsed.port
                    and parsed.netloc == f"127.0.0.1:{parsed.port}" and not parsed.path
                    and not parsed.query and not parsed.fragment):
                return origin
        except (ValueError, TypeError):
            pass
    if normalize_origin(origin) != origin:
        raise ValueError("Site origin must be normalized")
    return origin


def _valid_day(value: str) -> bool:
    try:
        return date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False


def _safe_json(value, depth=0):
    if depth > 16:
        return None
    if isinstance(value, dict):
        return {key: _safe_json(item, depth + 1) for key, item in value.items()
                if isinstance(key, str) and not _SECRET_FIELD.search(key)}
    if isinstance(value, list):
        return [_safe_json(item, depth + 1) for item in value[:5000]]
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return None


def _safe_retry_after(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if re.fullmatch(r"[0-9]{1,10}", value):
        return value
    if _HTTP_DATE.fullmatch(value):
        try:
            canonical = format_datetime(parsedate_to_datetime(value), usegmt=True)
            if canonical == value:
                return canonical
        except (ValueError, TypeError, OverflowError):
            pass
    return None


def _response(value: object) -> HttpResponse:
    if not isinstance(value, dict):
        raise CheckinError("failed", "Invalid browser response")
    error = value.get("error")
    if error == "timeout":
        raise CheckinError("failed", "Browser request timed out")
    if error == "origin":
        raise CheckinError("needs_login", "Browser page left the selected site")
    if error:
        raise CheckinError("failed", "Browser request failed")
    status = value.get("status")
    if type(status) is not int or not 100 <= status <= 599:
        raise CheckinError("failed", "Invalid browser response")
    content_type = value.get("content_type", "")
    content_type = content_type.split(";", 1)[0].strip().lower() if isinstance(content_type, str) else ""
    if not re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", content_type):
        content_type = "application/octet-stream"
    data = _safe_json(value.get("data")) if (
        content_type == "application/json" or content_type.endswith("+json")
    ) else None
    headers = {}
    if isinstance(value.get("headers"), dict):
        for name, item in value["headers"].items():
            if isinstance(name, str) and name.lower() == "retry-after":
                retry = _safe_retry_after(item)
                if retry is not None:
                    headers["retry-after"] = retry
            elif isinstance(name, str) and name.lower() == "cf-mitigated" and item == "challenge":
                headers["cf-mitigated"] = "challenge"
    return HttpResponse(status, data, content_type, headers)


class BrowserTransport:
    def __init__(self, site: SiteConfig, page, *, request_timeout_ms: int = 15000,
                 allow_test_localhost: bool = False, _context_guarded: bool = False):
        self.site = site
        self.page = page
        self.origin = _validate_origin(site.origin, allow_test_localhost)
        if site.family not in _FAMILIES:
            raise ValueError("Unsupported site family")
        for path in (site.login_path, site.user_path, site.checkin_path, site.status_path, site.page_path):
            if path and (validate_request_path(path) != path or urlsplit(path).query):
                raise ValueError("Only registered relative request paths are accepted")
        if type(request_timeout_ms) is not int or not 1 <= request_timeout_ms <= 120000:
            raise ValueError("Invalid browser timeout")
        self._request_timeout_ms = request_timeout_ms
        self._grant = None
        self._login_mode = False
        self._human_interactive = False
        self._popup_seen = False
        self._fresh_used = False
        self._logout_grant = False
        self._blocked_login = False
        # Only a site's own identity requests can populate this page-local bridge.
        scope = {"origin": self.origin, "user_path": site.user_path, "family": site.family,
                 "timezone": site.timezone, "max_body": _MAX_BODY}
        self.page.add_init_script(_AUTH_OBSERVER.replace("SCOPE_JSON", json.dumps(scope, ensure_ascii=True)))
        if not _context_guarded:
            self.page.route("**/*", self._guard_request)
        self.page.on("popup", self._reject_popup)

    def _assert_origin(self):
        if self.page.is_closed() or _origin(self.page.url) != self.origin:
            raise CheckinError("needs_login", "Browser page left the selected site")

    def _validate_request(self, method: str, path: str):
        validate_request_path(path)
        parsed = urlsplit(path)
        allowed = {("GET", self.site.user_path)}
        if self.site.family == "newapi":
            allowed.add(("GET", "/api/status"))
        if self.site.status_path:
            allowed.add(("GET", self.site.status_path))
        if self.site.checkin_path and self.site.family != "agentrouter":
            allowed.add(("POST", self.site.checkin_path))
        if (method, parsed.path) not in allowed:
            raise ValueError("Request is outside the registered site routes")
        if not parsed.query:
            return
        try:
            pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=8)
        except ValueError:
            raise ValueError("Request query is not registered") from None
        query = dict(pairs)
        if len(query) != len(pairs):
            raise ValueError("Request query is not registered")
        valid = False
        if method == "GET":
            if self.site.family == "sub2api":
                valid = query == {"timezone": self.site.timezone}
            elif parsed.path == self.site.status_path:
                if self.site.family == "newapi":
                    valid = set(query) == {"month"} and _valid_day(query["month"] + "-01")
                elif self.site.family == "agentrouter":
                    valid = query == {"type": "4", "p": "0", "page_size": "20"}
                    if set(query) == {"type", "p", "page_size", "start_timestamp", "end_timestamp"}:
                        start, end = query["start_timestamp"], query["end_timestamp"]
                        valid = (query["type"] == "4" and query["p"] == "0" and query["page_size"] == "20"
                                 and bool(re.fullmatch(r"[1-9][0-9]{0,11}", start))
                                 and bool(re.fullmatch(r"[1-9][0-9]{0,11}", end))
                                 and 0 <= int(end) - int(start) < 90000)
                elif self.site.family == "sidrune":
                    day = query.get("start_date", "")
                    valid = _valid_day(day) and query == {
                        "page": "1", "page_size": "20", "type": "checkin", "start_date": day, "end_date": day,
                    }
        elif method == "POST" and self.site.family == "newapi":
            token = query.get("turnstile")
            valid = set(query) == {"turnstile"} and isinstance(token, str) and bool(
                re.fullmatch(r"[\x21-\x7e]{1,16384}", token)
            )
        if not valid:
            raise ValueError("Request query is not registered")

    def _guard_request(self, route):
        """A one-shot marker prevents page-load or concurrent script check-ins."""
        request = route.request
        try:
            origin = _origin(request.url)
            parsed = urlsplit(request.url)
            path = parsed.path + ("?" + parsed.query if parsed.query else "")
            marker = request.header_value("x-daily-checkin-request")
            if marker:
                grant = self._grant
                if (grant and origin == self.origin and request.frame == self.page.main_frame
                        and (request.method, path) == grant[1:] and secrets.compare_digest(marker, grant[0])):
                    self._grant = None
                    route.continue_()
                else:
                    route.abort()
                return
            if origin == self.origin and parsed.path == "/api/user/logout":
                route.abort()
                return
            if (not self._login_mode and origin == self.origin
                    and (parsed.path == self.site.login_path or parsed.path.startswith("/api/oauth/"))):
                self._blocked_login = True
                route.abort()
                return
            if request.is_navigation_request() and request.frame == self.page.main_frame:
                if origin != self.origin and not (self._login_mode and origin in _PROVIDER_ORIGINS):
                    route.abort()
                    return
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                is_login = self._login_mode and (
                    origin in _PROVIDER_ORIGINS or (
                        origin == self.origin and parsed.path in _LOGIN_POST_PATHS | {self.site.login_path}
                        and parsed.path not in _CHECKIN_PATHS | {self.site.checkin_path}
                    )
                )
                if not is_login and not self._human_verification_request(request, origin, parsed.path):
                    route.abort()
                    return
            route.continue_()
        except Exception:
            with suppress(Exception):
                route.abort()

    def _human_verification_request(self, request, origin: str, path: str) -> bool:
        if (not self._human_interactive or not self._login_mode or request.method != "POST"
                or origin not in {self.origin, _CF_CHALLENGE_ORIGIN}
                or not path.startswith(_CF_CHALLENGE_PREFIX)):
            return False
        try:
            validate_request_path(path)
            frame = request.frame
            if frame.page is not self.page or _origin(frame.url) not in {self.origin, _CF_CHALLENGE_ORIGIN}:
                return False
            for _ in range(32):
                if frame is self.page.main_frame:
                    return True
                frame = frame.parent_frame
                if frame is None or frame.page is not self.page:
                    return False
        except Exception:
            return False
        return False

    def _reject_popup(self, popup):
        # Never adopt another tab's callback or read another origin's credentials.
        self._popup_seen = True
        with suppress(Exception):
            popup.close()

    def _select_provider(self, method: str, *, required: bool = False, deadline: float | None = None) -> bool:
        if method not in {"github", "linuxdo"}:
            raise CheckinError("needs_login", "A normal site login is required")
        deadline = deadline if deadline is not None else time.monotonic() + 5
        label = r"GitHub" if method == "github" else r"Linux(?:\s*DO|\.do)"
        name = re.compile(
            rf"^(?:{label}|(?:Continue|Sign in|Log in|Login) with {label}|"
            rf"\u4f7f\u7528\s*{label}\s*\u767b\u5f55|{label}\s*\u767b\u5f55)$", re.I
        )
        try:
            while time.monotonic() < deadline:
                if self.page.is_closed() or self._popup_seen:
                    raise CheckinError("needs_login", "Login must finish in the original site page")
                if _origin(self.page.url) != self.origin or urlsplit(self.page.url).path != self.site.login_path:
                    if not required:
                        return False
                    raise CheckinError("needs_login", "A normal site login is required")
                controls = self.page.get_by_role("button", name=name).or_(self.page.get_by_role("link", name=name))
                visible = [controls.nth(index) for index in range(controls.count())
                           if controls.nth(index).is_visible()]
                if len(visible) > 1:
                    raise CheckinError("needs_login", "A unique site login control was not found")
                remaining_ms = int((deadline - time.monotonic()) * 1000)
                if remaining_ms <= 0:
                    break
                if visible:
                    self._assert_origin()
                    if urlsplit(self.page.url).path != self.site.login_path:
                        raise CheckinError("needs_login", "A normal site login is required")
                    visible[0].click(timeout=min(5000, remaining_ms))
                    if self._popup_seen:
                        raise CheckinError("needs_login", "Login must finish in the original site page")
                    return True
                self.page.wait_for_timeout(min(250, remaining_ms))
            if not required:
                return False
            raise CheckinError("needs_login", "A unique site login control was not found")
        except CheckinError:
            raise
        except Exception:
            raise CheckinError("needs_login", "A normal site login is required") from None

    def _identity(self) -> Identity:
        from .adapters import SiteAdapter

        try:
            identity = SiteAdapter(self.site, self).identity()
        except CheckinError as error:
            if error.state == "uncertain":
                raise CheckinError("unsupported", "Login identity API response was not recognized") from None
            raise
        if self.site.expected_uid is not None and identity.uid != str(self.site.expected_uid):
            raise CheckinError("identity_mismatch", "The signed-in account does not match the bound identity")
        return identity

    def _wait_identity(self, timeout: int, *, deadline: float | None = None) -> Identity:
        deadline = deadline if deadline is not None else time.monotonic() + timeout
        retry_states = {"needs_login", "failed"}
        if self._human_interactive:
            retry_states.add("needs_verification")
        while time.monotonic() < deadline:
            if self._popup_seen or self.page.is_closed():
                raise CheckinError("needs_login", "Login must finish in the original site page")
            if _origin(self.page.url) == self.origin:
                previous_timeout = self._request_timeout_ms
                self._request_timeout_ms = min(previous_timeout, max(1, int((deadline - time.monotonic()) * 1000)))
                try:
                    return self._identity()
                except CheckinError as error:
                    if error.state not in retry_states:
                        raise
                finally:
                    self._request_timeout_ms = previous_timeout
            try:
                self.page.wait_for_timeout(min(250, max(1, int((deadline - time.monotonic()) * 1000))))
            except Exception:
                raise CheckinError("needs_login", "Login was not confirmed before the timeout") from None
        raise CheckinError("needs_login", "Login was not confirmed before the timeout")

    def detect_challenge(self) -> Challenge | None:
        self._assert_origin()
        path = urlsplit(self.page.url).path
        if path not in {self.site.page_path, self.site.login_path}:
            return None
        try:
            metadata = self.page.evaluate(_WIDGET, {"origin": self.origin})
            if not metadata and self.site.family == "newapi":
                response = self.request("GET", "/api/status")
                body = response.data
                if response.status == 200 and isinstance(body, dict) and body.get("success") is True:
                    settings = body.get("data")
                    if isinstance(settings, dict) and settings.get("turnstile_check") is True:
                        metadata = {"sitekey": settings.get("turnstile_site_key")}
        except CheckinError:
            raise
        except Exception:
            raise CheckinError("needs_verification", "Verification metadata could not be read") from None
        if not isinstance(metadata, dict):
            return None
        sitekey, action, cdata = (metadata.get(key) for key in ("sitekey", "action", "cdata"))
        if not isinstance(sitekey, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sitekey):
            return None
        for value, limit in ((action, 32), (cdata, 255)):
            if value is not None and (not isinstance(value, str) or not re.fullmatch(
                rf"[A-Za-z0-9_-]{{0,{limit}}}", value
            )):
                return None
        return Challenge(self.origin + path, sitekey, action or None, cdata or None)

    def fresh_login(self, login_method: str) -> HttpResponse:
        if (self.site.family != "agentrouter" or self.site.expected_uid is None or self._fresh_used
                or login_method not in {"github", "linuxdo"} or login_method != self.site.login_method):
            raise CheckinError("needs_login", "A verified interactive site login is required")
        self._assert_origin()
        self._identity()
        self._fresh_used = True
        self._logout_grant = True
        try:
            logout = self._dispatch("GET", "/api/user/logout", None, {})
            if not (isinstance(logout.data, dict) and (
                logout.status == 401 or logout.status == 200 and logout.data.get("success") is True
            )):
                raise CheckinError("needs_login", "AgentRouter logout was not confirmed")
            if self.page.evaluate(_CLEAR_AUTH_DISPLAY, {"origin": self.origin, "operation": "clear_auth_state"}) is not True:
                raise CheckinError("needs_login", "AgentRouter logout was not confirmed")
        except Exception:
            raise CheckinError("needs_login", "AgentRouter logout was not confirmed") from None
        finally:
            self._logout_grant = False
        expected_path = "/api/oauth/" + login_method
        tracked = set()
        captured = []
        capture_error = []
        enabled = False
        callback_seen = False
        fresh_nonce = secrets.token_urlsafe(24)

        def on_request(request):
            nonlocal callback_seen
            try:
                if (enabled and len(tracked) < 4 and request.frame == self.page.main_frame
                        and request.method == "GET" and _origin(request.url) == self.origin
                        and urlsplit(request.url).path == expected_path):
                    tracked.add(request)
                    callback_seen = True
            except Exception:
                pass

        def accept_payload(payload, status=200):
            if captured or capture_error:
                return
            data = payload.get("data") if isinstance(payload, dict) else None
            if (status != 200 or not isinstance(data, dict) or payload.get("success") is not True
                    or not valid_uid(data.get("id"))):
                capture_error.append("needs_login")
                return
            if str(data["id"]) != self.site.expected_uid:
                capture_error.append("identity_mismatch")
                return
            captured.append(HttpResponse(200, {
                "success": True,
                "data": {key: _safe_json(value) for key, value in data.items() if key in _LOGIN_EVIDENCE_FIELDS},
                "message": "bind" if payload.get("message") == "bind" else "",
            }))

        def on_response(response):
            if response.request not in tracked or captured or capture_error:
                return
            tracked.discard(response.request)
            try:
                mime = response.header_value("content-type") or ""
                if response.status != 200 or mime.partition(";")[0].strip().lower() != "application/json":
                    capture_error.append("needs_login")
                    return
                body = response.body()
                if len(body) > _MAX_BODY:
                    capture_error.append("needs_login")
                    return
                payload = json.loads(body)
                accept_payload(payload)
            except Exception:
                # The frontend may navigate before CDP can read the body. Its
                # page-local, nonce-bound safe projection survives that navigation.
                pass

        previous_mode = self._login_mode
        self._login_mode = True
        self.page.on("request", on_request)
        self.page.on("response", on_response)
        deadline = time.monotonic() + 30
        try:
            self.page.goto(self.origin + self.site.login_path, wait_until="domcontentloaded", timeout=15000)
            if self.page.evaluate(_FRESH_EVIDENCE, {"origin": self.origin, "operation": "arm_fresh_evidence",
                                                  "nonce": fresh_nonce, "path": expected_path}) is not True:
                raise CheckinError("needs_login", "A verified interactive site login is required")
            enabled = True
            self._select_provider(login_method, required=True, deadline=deadline)
            while time.monotonic() < deadline:
                if self._popup_seen or self.page.is_closed():
                    raise CheckinError("needs_login", "Login must finish in the original site page")
                if callback_seen and not captured and _origin(self.page.url) == self.origin:
                    try:
                        evidence = self.page.evaluate(_FRESH_EVIDENCE, {
                            "origin": self.origin, "operation": "read_fresh_evidence", "nonce": fresh_nonce,
                        })
                    except Exception:
                        evidence = None
                    if isinstance(evidence, dict) and evidence.get("nonce") == fresh_nonce:
                        accept_payload(evidence.get("body"), evidence.get("status"))
                if capture_error:
                    if capture_error[0] == "identity_mismatch":
                        raise CheckinError("identity_mismatch", "The signed-in account does not match the bound identity")
                    raise CheckinError("needs_login", "A verified interactive site login is required")
                if captured and _origin(self.page.url) == self.origin:
                    remaining_ms = int((deadline - time.monotonic()) * 1000)
                    if remaining_ms <= 0:
                        break
                    previous_timeout = self._request_timeout_ms
                    self._request_timeout_ms = min(previous_timeout, remaining_ms)
                    try:
                        self._identity()
                    except CheckinError as error:
                        if error.state not in {"needs_login", "failed"}:
                            raise
                    else:
                        return captured.pop()
                    finally:
                        self._request_timeout_ms = previous_timeout
                self.page.wait_for_timeout(min(250, max(1, int((deadline - time.monotonic()) * 1000))))
            raise CheckinError("needs_login", "A verified interactive site login is required")
        except CheckinError:
            raise
        except Exception:
            raise CheckinError("needs_login", "A verified interactive site login is required") from None
        finally:
            self._login_mode = previous_mode
            if _origin(self.page.url) == self.origin:
                with suppress(Exception):
                    self.page.evaluate(_FRESH_EVIDENCE, {"origin": self.origin, "operation": "clear_fresh_evidence"})
            with suppress(Exception):
                self.page.remove_listener("request", on_request)
            with suppress(Exception):
                self.page.remove_listener("response", on_response)
            tracked.clear()
            captured.clear()

    def request(self, method: str, path: str, *, json_body: dict | None = None,
                headers: dict[str, str] | None = None) -> HttpResponse:
        self._validate_request(method, path)
        if (json_body is not None and (method != "POST" or not isinstance(json_body, dict))):
            raise ValueError("Invalid request body")
        if json_body:
            token = json_body.get("turnstile_token")
            if (self.site.family not in {"sub2api", "sidrune"} or set(json_body) != {"turnstile_token"}
                    or not isinstance(token, str) or not re.fullmatch(r"[\x21-\x7e]{0,16384}", token)):
                raise ValueError("Request body is not registered")
        try:
            if len(json.dumps(json_body, allow_nan=False)) > 32768:
                raise ValueError("Invalid request body")
        except (TypeError, ValueError):
            raise ValueError("Invalid request body") from None
        scoped_headers = {}
        if headers is not None and not isinstance(headers, dict):
            raise ValueError("Request header is not registered")
        for name, value in (headers or {}).items():
            if (not isinstance(name, str) or name.lower() not in {"new-api-user", "x-user-id"}
                    or not valid_uid(value) or str(value) != self.site.expected_uid
                    or name.lower() in scoped_headers):
                raise ValueError("Request header is not registered")
            scoped_headers[name.lower()] = str(value)
        return self._dispatch(method, path, json_body, scoped_headers)

    def _dispatch(self, method: str, path: str, json_body: dict | None, headers: dict) -> HttpResponse:
        if path == "/api/user/logout":
            if not (self.site.family == "agentrouter" and self._fresh_used and self._logout_grant):
                raise CheckinError("needs_login", "AgentRouter logout was not authorized")
            self._logout_grant = False
        self._assert_origin()
        nonce = secrets.token_urlsafe(24)
        self._grant = (nonce, method, path)
        payload = {"origin": self.origin, "family": self.site.family, "method": method, "path": path,
                   "body": json_body, "headers": headers, "timeout": self._request_timeout_ms,
                   "max_body": _MAX_BODY, "request_nonce": nonce}
        try:
            result = self.page.evaluate(_FETCH, payload)
            dispatched = self._grant is None
        except PlaywrightTimeoutError:
            raise CheckinError("failed", "Browser request timed out") from None
        except Exception:
            raise CheckinError("failed", "Browser request failed") from None
        finally:
            self._grant = None
        response = _response(result)
        if not dispatched:
            raise CheckinError("failed", "Browser request was not dispatched")
        return response


class BrowserFactory:
    """Caller holds ProcessLock across all sessions, including interactive login.

    ``allow_test_localhost`` is exclusively for isolated loopback fixtures. The
    CLI and HTTP API must never expose it as a production option.
    """

    def __init__(self, data_dir: Path, *, headless: bool = True, allow_test_localhost: bool = False):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.headless = headless
        self._allow_test_localhost = allow_test_localhost

    @contextmanager
    def _session(self, site: SiteConfig, *, headless: bool, login_mode: bool):
        _validate_origin(site.origin, self._allow_test_localhost)
        if sys.platform.startswith("linux") and os.geteuid() == 0:
            raise CheckinError("failed", "Sandboxed Chromium requires a non-root user")
        profile = self.data_dir / "browser-profile"
        if profile.is_symlink() or profile.resolve() != profile:
            raise CheckinError("failed", "Dedicated browser profile is not a regular directory")
        with _PROFILE_GUARD:
            if profile in _ACTIVE_PROFILES:
                raise CheckinError("failed", "Dedicated browser profile is already in use")
            _ACTIVE_PROFILES.add(profile)
        runtime = context = instance = None

        def guard_context(route):
            try:
                if instance is None or route.request.frame.page is not instance.page:
                    route.abort()
                    return
                instance._guard_request(route)
            except Exception:
                with suppress(Exception):
                    route.abort()

        try:
            try:
                profile.mkdir(parents=True, exist_ok=True, mode=0o700)
                runtime = sync_playwright().start()
                context = runtime.chromium.launch_persistent_context(
                    str(profile), headless=headless, chromium_sandbox=True,
                    service_workers="block", accept_downloads=False,
                    args=["--disable-background-networking", "--no-first-run", "--disable-session-crashed-bubble"],
                )
                # Popup initial requests precede the page's popup event and are
                # invisible to page.route(). Guard the context before new pages.
                context.route("**/*", guard_context)
                page = context.new_page()
                for old_page in context.pages:
                    if old_page is not page:
                        old_page.close()
                instance = BrowserTransport(site, page, allow_test_localhost=self._allow_test_localhost,
                                            _context_guarded=True)
                instance._login_mode = login_mode
                instance._human_interactive = login_mode and not headless
                path = site.login_path if login_mode else site.page_path
                page.goto(site.origin + path, wait_until="domcontentloaded", timeout=30000)
                if not login_mode:
                    instance._assert_origin()
            except CheckinError:
                raise
            except Exception:
                if instance is not None and instance._blocked_login:
                    raise CheckinError("needs_login", "A normal site login is required") from None
                raise CheckinError("failed", "Dedicated browser could not be opened") from None
            yield instance
        finally:
            cleanup_ok = True
            if context is not None:
                try:
                    context.close()
                except Exception:
                    cleanup_ok = False
            if runtime is not None:
                try:
                    runtime.stop()
                except Exception:
                    cleanup_ok = False
            if cleanup_ok:
                with _PROFILE_GUARD:
                    _ACTIVE_PROFILES.discard(profile)
            else:
                # Unknown browser liveness must not permit a competing profile.
                raise CheckinError("failed", "Dedicated browser did not close safely") from None

    @contextmanager
    def open(self, site: SiteConfig):
        with self._session(site, headless=self.headless, login_mode=False) as instance:
            yield instance

    def login(self, site: SiteConfig, *, timeout: int = 300) -> Identity:
        if type(timeout) is not int or not 1 <= timeout <= 3600:
            raise ValueError("Invalid login timeout")
        if site.login_method not in {"manual", "linuxdo", "github"}:
            raise ValueError("Unsupported login method")
        with self._session(site, headless=False, login_mode=True) as instance:
            deadline = time.monotonic() + timeout
            if site.login_method != "manual":
                instance._select_provider(site.login_method, deadline=min(deadline, time.monotonic() + 5))
            return instance._wait_identity(timeout, deadline=deadline)
