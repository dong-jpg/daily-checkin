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
_FAMILIES = {"newapi", "anyrouter", "sub2api", "sidrune", "welfare", "agentrouter", "rainyun",
             "altare"}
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
#: Only the Altare console authenticates through these; the shared set above must
#: not widen the login window on every other family's origin.
_ALTARE_LOGIN_POST_PATHS = {
    "/api/auth/login", "/api/auth/login/challenge", "/api/auth/login/challenge/resend",
    "/api/auth/step-up/verify",
}
_CHECKIN_PATHS = {
    "/api/user/checkin", "/api/user/sign_in", "/api/user/daily", "/api/checkin",
    "/api/v1/check-in", "/api/v1/welfare/checkin",
}
_TENANT_PLACEHOLDER = "{tenant}"
_ALTARE_TEAMS_PATH = "/api/tenants"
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
        } else if (p.family === 'altare') {
            const token = read('manhattan_token');
            if (typeof token === 'string' && /^[\x21-\x7e]{1,16384}$/.test(token))
                headers.authorization = 'Bearer ' + token;
            if (p.method === 'POST') {
                try {headers['Idempotency-Key'] = crypto.randomUUID();} catch {}
            }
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


# Rainyun check-in is a page action, so these fixed scripts are the entire DOM
# surface this tool exposes: no selector is accepted from configuration, the UI or
# a site record, and each action is a closed list of steps.
_RAINYUN_STATE = r"""(p) => {
    const text = (selector) => {
        const node = document.querySelector(selector);
        if (!node) return null;
        return (node.textContent || '').trim().slice(0, 200);
    };
    const app = document.querySelector(p.app);
    return {badge: text(p.badge), title: text(p.title), status: text(p.status),
            shell: !!(app && app.children.length)};
}"""
_RAINYUN_CLICK = r"""(p) => {
    const button = document.querySelector(p.button);
    if (!button) return {clicked: false, reason: 'missing'};
    const badge = button.querySelector('.badge');
    const label = badge ? (badge.textContent || '').trim() : '';
    if (label.includes(p.signed_mark)) return {clicked: false, signed: true};
    if (label && label !== p.unsigned) return {clicked: false, reason: 'prerequisite'};
    button.scrollIntoView({block: 'center'});
    button.click();
    return {clicked: true};
}"""
_RAINYUN_REWARD = r"""(p) => {
    const options = Array.from(document.querySelectorAll(p.reward));
    const target = options.find((node) => (node.textContent || '').includes(p.label));
    if (!target || target.disabled) return false;
    target.scrollIntoView({block: 'center'});
    target.click();
    return true;
}"""
_RAINYUN_CAP_CLICK = r"""(p) => {
    const widget = document.querySelector(p.widget);
    if (!widget) return 'absent';
    if (!widget.shadowRoot) return 'pending';
    const trigger = widget.shadowRoot.querySelector('.captcha-trigger');
    if (!trigger) return 'pending';
    if (trigger.hasAttribute('disabled')) return 'disabled';
    trigger.click();
    return 'clicked';
}"""
_RAINYUN_CAP_STATE = r"""(p) => {
    const widget = document.querySelector(p.widget);
    if (!widget) return 'absent';
    if (!widget.shadowRoot) return 'pending';
    const container = widget.shadowRoot.querySelector('.captcha');
    if (!container) return 'absent';
    return container.getAttribute('data-state') || 'pending';
}"""
_RAINYUN_LOGIN_FILL = r"""(p) => {
    const set = (name, value) => {
        const field = document.querySelector('input[name="' + name + '"]');
        if (!field) return false;
        field.focus();
        field.value = value;
        field.dispatchEvent(new Event('input', {bubbles: true}));
        field.dispatchEvent(new Event('change', {bubbles: true}));
        return true;
    };
    if (!set(p.account_field, p.account)) return {filled: false};
    if (!set(p.password_field, p.password)) return {filled: false};
    const submit = document.querySelector(p.submit);
    if (!submit) return {filled: false};
    submit.click();
    return {filled: true};
}"""
_RAINYUN_SLIDER = "#tcaptcha_iframe_dy"
#: Point spending is closed to API keys, so renewal rides the signed-in page:
#: the fetch carries the page's cookies and POSTs replay the site's own CSRF
#: handshake (GET /user/csrf, X-CSRF-Token header, one retry on code 10012).
_RAINYUN_API = r"""async (p) => {
    const call = async (method, path, body, token) => {
        const headers = {Accept: 'application/json'};
        if (body) headers['Content-Type'] = 'application/json';
        if (token) headers['X-CSRF-Token'] = token;
        const response = await fetch(p.base + path, {
            method: method, credentials: 'include', headers: headers,
            ...(body ? {body: JSON.stringify(body)} : {}),
        });
        let parsed = null;
        try { parsed = await response.json(); } catch (error) {}
        return {status: response.status,
                code: parsed ? parsed.code : null,
                message: parsed && typeof parsed.message === 'string'
                    ? parsed.message.slice(0, 200) : null,
                data: parsed ? parsed.data : null};
    };
    const csrf = async () => {
        const fetched = await call('GET', '/user/csrf', null, null);
        return fetched.code === 200 && typeof fetched.data === 'string'
            && fetched.data.length > 8 ? fetched.data : fetched;
    };
    let token = null;
    if (p.method === 'POST') {
        const fetched = await csrf();
        if (typeof fetched !== 'string') return fetched;
        token = fetched;
    }
    let result = await call(p.method, p.path, p.payload, token);
    if (p.method === 'POST' && result.code === 10012) {
        const fresh = await csrf();
        if (typeof fresh === 'string') result = await call(p.method, p.path, p.payload, fresh);
    }
    return result;
}"""
#: The API surface the page channel may call: a bounded path plus one bounded
#: query. RainyunWebClient builds only these shapes.
_RAINYUN_API_PATH = re.compile(r"/[A-Za-z0-9_./-]{1,100}(?:\?[A-Za-z0-9_=&.-]{1,80})?")
#: The sub2api password login: one POST to the family's own auth endpoint. The
#: token the site returns is stored only in the site's own localStorage -- the
#: same key its SPA uses -- so no secret is ever returned to Python.
_SUB2API_LOGIN = r"""async (p) => {
    const response = await fetch(p.login_url, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
        body: JSON.stringify({email: p.account, password: p.password}),
    });
    let parsed = null;
    try { parsed = await response.json(); } catch (error) {}
    const data = parsed && typeof parsed === 'object' ? parsed.data : null;
    const token = data && typeof data.access_token === 'string'
        && data.access_token.length > 16 ? data.access_token : null;
    if (response.status === 200 && parsed && parsed.code === 0 && token) {
        localStorage.setItem('auth_token', token);
        if (typeof data.refresh_token === 'string' && data.refresh_token.length > 16)
            localStorage.setItem('refresh_token', data.refresh_token);
        if (typeof data.expires_in === 'number' && data.expires_in > 0)
            localStorage.setItem('token_expires_at', String(Date.now() + data.expires_in * 1000));
        if (data.user && typeof data.user === 'object')
            localStorage.setItem('auth_user', JSON.stringify(data.user));
        return {status: response.status, code: parsed.code, stored: true};
    }
    return {status: response.status,
            code: parsed ? parsed.code : null,
            message: parsed && typeof parsed.message === 'string'
                ? parsed.message.slice(0, 200) : null,
            stored: false};
}"""
_BROWSER_CHANNEL = "DAILY_CHECKIN_BROWSER_CHANNEL"
_BROWSER_HEADLESS = "DAILY_CHECKIN_BROWSER_HEADLESS"
_BROWSER_NO_SANDBOX = "DAILY_CHECKIN_BROWSER_NO_SANDBOX"
_CHANNEL_NAME = re.compile(r"[a-z]{3,16}")
_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}
_RAINYUN_STATE_TIMEOUT = 15.0
#: The SPA boots only after its multi-megabyte chunk downloads; on a cold
#: profile cache that crawl can take minutes (observed 2026-12-15), so the
#: state read first waits for the shell and only then times out on the badge.
_RAINYUN_BOOT_TIMEOUT = 240.0
_RAINYUN_ACTION_TIMEOUT = 120.0
_RAINYUN_SIGNED_TIMEOUT = 60.0
_RAINYUN_CAP_MOUNT_TIMEOUT = 15.0
#: The Cap widget names its reason before it cancels a challenge it will not
#: solve, so these marks mean the site wants a person rather than a longer wait.
_RAINYUN_BLOCK_MARKS = ("instr_blocked", "automated_browser")
_RAINYUN_LOGIN_TIMEOUT = 60.0
_RAINYUN_FORM_TIMEOUT = 15.0
_RAINYUN_CLICK_GRANTS = 8
_RAINYUN_LOGIN_GRANTS = 12


def browser_channel() -> str | None:
    """An installed browser channel such as chrome, or None for the bundled one."""
    value = os.environ.get(_BROWSER_CHANNEL, "").strip().lower()
    return value if _CHANNEL_NAME.fullmatch(value) else None


def browser_headless(default: bool) -> bool:
    """Operators can only turn a headed default off for a headless-only display."""
    value = os.environ.get(_BROWSER_HEADLESS, "").strip().lower()
    if value in _FALSY:
        return False
    if value in _TRUTHY:
        return True
    return default


def browser_sandbox() -> bool:
    """Chromium sandboxing stays on unless an operator opts out explicitly.

    A container that forbids user namespaces cannot create the sandbox at all,
    so this switch is the only way to start the dedicated browser there. It is
    never inferred from the environment or the site: silence keeps the sandbox.
    """
    return os.environ.get(_BROWSER_NO_SANDBOX, "").strip().lower() not in _TRUTHY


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
        # A DOM action may temporarily admit a bounded number of its own site's
        # mutations; the count is consumed per request and restored afterwards.
        self._dom_grants = 0
        # Auto login is attempted once per session: a failure means a person has
        # to finish the login, never that the tool should try again.
        self._auto_login_used = False
        self._login_post_paths = _LOGIN_POST_PATHS | (
            _ALTARE_LOGIN_POST_PATHS if site.family == "altare" else frozenset())
        # A check-in click needs the site's API and its proof-of-work origin;
        # the window closes as soon as the action returns.
        self._rainyun_action = False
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
        if self.site.family == "sub2api":
            # The daily lottery rides the same one-shot grant as the check-in.
            from .sub2api_lottery import DRAW_PATH, STATUS_PATH

            allowed.add(("GET", STATUS_PATH))
            allowed.add(("POST", DRAW_PATH))
        # A tenant-scoped route is admitted by _tenant_template_route only; the
        # unexpanded template itself must never count as a registered path.
        if self.site.status_path and _TENANT_PLACEHOLDER not in self.site.status_path:
            allowed.add(("GET", self.site.status_path))
        if (self.site.checkin_path and self.site.family != "agentrouter"
                and _TENANT_PLACEHOLDER not in self.site.checkin_path):
            allowed.add(("POST", self.site.checkin_path))
        if (method, parsed.path) not in allowed and not self._tenant_template_route(method, parsed.path):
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

    def _tenant_template_route(self, method: str, path: str) -> bool:
        """A team-scoped route whose one {tenant} segment is validated here."""
        if self.site.family != "altare" or method not in {"GET", "POST"}:
            return False
        if method == "GET" and path == _ALTARE_TEAMS_PATH:
            return True
        template = self.site.status_path if method == "GET" else self.site.checkin_path
        if not template:
            return False
        prefix, marker, suffix = template.partition(_TENANT_PLACEHOLDER)
        if not marker or not path.startswith(prefix) or not path.endswith(suffix):
            return False
        tenant = path[len(prefix):len(path) - len(suffix)]
        return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tenant))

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
            if (self._dom_grants > 0 and origin == self.origin
                    and request.frame is self.page.main_frame):
                self._dom_grants -= 1
                route.continue_()
                return
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                is_login = self._login_mode and (
                    origin in _PROVIDER_ORIGINS or (
                        origin == self.origin and parsed.path in self._login_post_paths | {self.site.login_path}
                        and parsed.path not in _CHECKIN_PATHS | {self.site.checkin_path}
                    )
                )
                if not is_login and self._login_mode and self.site.family == "rainyun":
                    from .rainyun import API_ORIGIN, LOGIN_POST_PATH

                    is_login = origin == API_ORIGIN and parsed.path == LOGIN_POST_PATH
                if not is_login and self._rainyun_action and self.site.family == "rainyun":
                    from .rainyun import API_ORIGIN, CAP_ORIGIN

                    is_login = origin in {API_ORIGIN, CAP_ORIGIN}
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
        from .adapters import adapter_for

        try:
            identity = adapter_for(self.site, self).identity()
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

    # Rainyun reaches the page only through these five closed actions. Every
    # selector they use is a module constant, and each admits a bounded number of
    # its own site's mutations for the duration of the action alone.

    def _rainyun_page(self) -> None:
        if self.site.family != "rainyun":
            raise ValueError("The page channel is only available to the rainyun family")
        self._assert_origin()

    def _rainyun_snapshot(self) -> dict:
        from .rainyun import (APP_SELECTOR, BADGE_SELECTOR, STATUS_SELECTOR, TITLE_SELECTOR,
                              state_from_page)

        try:
            raw = self.page.evaluate(_RAINYUN_STATE, {
                "app": APP_SELECTOR, "badge": BADGE_SELECTOR,
                "title": TITLE_SELECTOR, "status": STATUS_SELECTOR})
        except Exception:
            raise CheckinError("failed", "The site state could not be read") from None
        state = state_from_page(raw)
        state["shell"] = isinstance(raw, dict) and raw.get("shell") is True
        return state

    def open_checkin_page(self) -> None:
        self._rainyun_page()
        try:
            # app.rainyun.com holds domcontentloaded open (observed 2026-12-15),
            # so navigation stops at commit and the page actions settle instead.
            self.page.goto(self.origin + self.site.page_path, wait_until="commit", timeout=30000)
        except Exception:
            raise CheckinError("failed", "The check-in page could not be opened") from None
        self._rainyun_page()

    def read_site_state(self) -> dict:
        self._rainyun_page()
        boot_deadline = time.monotonic() + _RAINYUN_BOOT_TIMEOUT
        settled_deadline = None
        while True:
            state = self._rainyun_snapshot()
            if state["authenticated"] or self.page.is_closed():
                return state
            # The shell marks the SPA as booted; only then can a missing badge
            # mean "signed out" rather than "still downloading chunks".
            if state["shell"] and settled_deadline is None:
                settled_deadline = time.monotonic() + _RAINYUN_STATE_TIMEOUT
            moment = time.monotonic()
            if moment >= boot_deadline or (settled_deadline is not None
                                           and moment >= settled_deadline):
                return state
            self.page.wait_for_timeout(250)

    def rainyun_api(self, method: str, path: str, payload: dict | None = None) -> dict:
        """One api.v2.rainyun.com call from inside the signed-in page.

        Point spending is closed to API keys, so the website session is the
        only channel that can renew; POSTs replay the site's CSRF handshake.
        """
        from .rainyun import API_ORIGIN

        self._rainyun_page()
        if method not in ("GET", "POST") or not isinstance(path, str) \
                or "//" in path or ".." in path \
                or not _RAINYUN_API_PATH.fullmatch(path):
            raise CheckinError("failed", "The Rainyun request was not recognized")
        if payload is not None and (not isinstance(payload, dict) or len(payload) > 16
                                    or not all(isinstance(key, str) and len(key) <= 40
                                               for key in payload)):
            raise CheckinError("failed", "The Rainyun request was not recognized")
        # The request guard refuses POSTs outside a login or a page action, so
        # this closed action arms the same rainyun action flag for its call.
        previous_action = self._rainyun_action
        self._rainyun_action = True
        try:
            raw = self.page.evaluate(_RAINYUN_API, {"base": API_ORIGIN, "method": method,
                                                    "path": path, "payload": payload})
        except Exception:
            raise CheckinError("failed", "The Rainyun API call did not complete") from None
        finally:
            self._rainyun_action = previous_action
        if not isinstance(raw, dict) or type(raw.get("status")) is not int \
                or not (raw.get("code") is None or type(raw.get("code")) is int) \
                or not (raw.get("message") is None or isinstance(raw.get("message"), str)):
            raise CheckinError("failed", "The Rainyun API response was not recognized")
        return {"status": raw["status"], "code": raw.get("code"),
                "message": raw.get("message"), "data": raw.get("data")}

    def click_checkin(self) -> dict:
        from .rainyun import BADGE_SIGNED_MARK, BADGE_UNSIGNED, BUTTON_SELECTOR

        self._rainyun_page()
        deadline = time.monotonic() + _RAINYUN_ACTION_TIMEOUT
        previous_grants = self._dom_grants
        self._dom_grants = _RAINYUN_CLICK_GRANTS
        self._rainyun_action = True
        try:
            try:
                outcome = self.page.evaluate(_RAINYUN_CLICK, {
                    "button": BUTTON_SELECTOR,
                    "unsigned": BADGE_UNSIGNED,
                    "signed_mark": BADGE_SIGNED_MARK,
                })
            except Exception:
                raise CheckinError("uncertain", "The check-in button state could not be read") from None
            if not isinstance(outcome, dict):
                raise CheckinError("uncertain", "The check-in button state was not recognized")
            if outcome.get("signed") is True:
                return {"signed": True}
            if outcome.get("clicked") is not True:
                if outcome.get("reason") == "prerequisite":
                    raise CheckinError("unsupported", "The site requires an account prerequisite first")
                raise CheckinError("unsupported", "The check-in button was not found")
            if not self._rainyun_reward(deadline):
                raise CheckinError("needs_verification", "The reward choice did not appear")
            if not self._rainyun_cap(deadline):
                raise CheckinError("needs_verification", "Human verification did not complete")
            # The proof of work can consume most of the action budget, so the
            # final confirmation gets its own window.
            return {"signed": self._rainyun_signed(time.monotonic() + _RAINYUN_SIGNED_TIMEOUT)}
        finally:
            self._dom_grants = previous_grants
            self._rainyun_action = False

    def _rainyun_reward(self, deadline: float) -> bool:
        from .rainyun import REWARD_LABEL, REWARD_SELECTOR

        while True:
            try:
                selected = self.page.evaluate(_RAINYUN_REWARD,
                                              {"reward": REWARD_SELECTOR, "label": REWARD_LABEL})
            except Exception:
                raise CheckinError("uncertain", "The reward choice could not be selected") from None
            if selected is True:
                return True
            if self.page.is_closed() or time.monotonic() >= deadline:
                return False
            self.page.wait_for_timeout(250)

    def _rainyun_cap(self, deadline: float) -> bool:
        from .rainyun import CAP_WIDGET

        # Cap states its own reason on the console before it cancels a challenge
        # it will not solve, and that console line is the only such statement.
        refused = []

        def on_console(message):
            text = getattr(message, "text", None)
            if isinstance(text, str) and any(mark in text for mark in _RAINYUN_BLOCK_MARKS):
                refused.append(text[:200])

        def reject_if_blocked() -> None:
            if refused:
                raise CheckinError("needs_verification",
                                   "The site refused automated verification of its challenge")

        # The widget mounts a few seconds after the reward is picked, so absence
        # only means "no verification needed" once that grace period has passed.
        mount_deadline = min(deadline, time.monotonic() + _RAINYUN_CAP_MOUNT_TIMEOUT)
        self.page.on("console", on_console)
        try:
            while True:
                try:
                    status = self.page.evaluate(_RAINYUN_CAP_CLICK, {"widget": CAP_WIDGET})
                except Exception:
                    raise CheckinError("needs_verification", "Human verification could not be started") from None
                if status == "clicked":
                    break
                if self.page.is_closed():
                    reject_if_blocked()
                    return False
                if status == "absent" and time.monotonic() >= mount_deadline:
                    reject_if_blocked()
                    return True
                if time.monotonic() >= deadline:
                    reject_if_blocked()
                    return False
                self.page.wait_for_timeout(400)
            while True:
                try:
                    state = self.page.evaluate(_RAINYUN_CAP_STATE, {"widget": CAP_WIDGET})
                except Exception:
                    reject_if_blocked()
                    return False
                if state in {"done", "absent"}:
                    reject_if_blocked()
                    return True
                if state == "error" or self.page.is_closed() or time.monotonic() >= deadline:
                    reject_if_blocked()
                    return False
                self.page.wait_for_timeout(400)
        finally:
            with suppress(Exception):
                self.page.remove_listener("console", on_console)

    def _rainyun_signed(self, deadline: float) -> bool:
        while True:
            state = self._rainyun_snapshot()
            if state.get("signed") is True:
                return True
            if self.page.is_closed() or time.monotonic() >= deadline:
                return False
            self.page.wait_for_timeout(250)

    def auto_login(self) -> str:
        from . import rainyun_login

        self._rainyun_page()
        if self._auto_login_used:
            raise CheckinError("needs_verification", "Auto login was already attempted in this session")
        self._auto_login_used = True
        pair = rainyun_login.credentials()
        if pair is None:
            raise CheckinError("needs_verification", "Auto login needs credentials in the environment")
        account, password = pair
        previous_mode, previous_grants = self._login_mode, self._dom_grants
        self._login_mode = True
        self._dom_grants = _RAINYUN_LOGIN_GRANTS
        try:
            try:
                self.page.goto(self.origin + self.site.login_path, wait_until="commit", timeout=30000)
            except Exception:
                raise CheckinError("needs_verification", "The login page could not be opened") from None
            # The site renders the form from its own script after DOMContentLoaded.
            try:
                for field in (rainyun_login.ACCOUNT_FIELD, rainyun_login.PASSWORD_FIELD):
                    self.page.wait_for_selector(f'input[name="{field}"]',
                                                timeout=int(_RAINYUN_FORM_TIMEOUT * 1000))
            except Exception:
                raise CheckinError("needs_verification", "The login form was not recognized") from None
            try:
                filled = self.page.evaluate(_RAINYUN_LOGIN_FILL, {
                    "account_field": rainyun_login.ACCOUNT_FIELD,
                    "password_field": rainyun_login.PASSWORD_FIELD,
                    "account": account,
                    "password": password,
                    "submit": rainyun_login.SUBMIT_SELECTOR,
                })
            except Exception:
                raise CheckinError("needs_verification", "The login form could not be filled") from None
            if not isinstance(filled, dict) or filled.get("filled") is not True:
                raise CheckinError("needs_verification", "The login form was not recognized")
            if not self._rainyun_login_settle():
                raise CheckinError("needs_verification", "The login was not confirmed")
            return "logged_in"
        finally:
            self._login_mode, self._dom_grants = previous_mode, previous_grants

    def sub2api_auto_login(self) -> str:
        """One password login against the family's own auth endpoint.

        The credentials come only from the environment (sub2api_login); the
        token the site returns is stored by the page action in the site's own
        localStorage and is never handed back to Python.
        """
        from . import sub2api_login

        self._assert_origin()
        if self.site.family != "sub2api":
            raise ValueError("The password login action is only available to the sub2api family")
        if self._auto_login_used:
            raise CheckinError("needs_verification", "Auto login was already attempted in this session")
        self._auto_login_used = True
        pair = sub2api_login.credentials(self.site.id)
        if pair is None:
            raise CheckinError("needs_verification", "Auto login needs credentials in the environment")
        account, password = pair
        previous_mode = self._login_mode
        self._login_mode = True
        try:
            try:
                raw = self.page.evaluate(_SUB2API_LOGIN, {
                    "login_url": self.origin + sub2api_login.LOGIN_PATH,
                    "account": account, "password": password})
            except Exception:
                raise CheckinError("needs_verification", "The login request did not complete") from None
            if (not isinstance(raw, dict) or set(raw) - {"status", "code", "stored", "message"}
                    or raw.get("stored") is not True
                    or raw.get("status") != 200 or raw.get("code") != 0):
                raise CheckinError("needs_verification", "The login was not confirmed")
            return "logged_in"
        finally:
            self._login_mode = previous_mode

    def _rainyun_login_settle(self) -> bool:
        from .rainyun import CAP_WIDGET

        deadline = time.monotonic() + _RAINYUN_LOGIN_TIMEOUT
        verification = False
        while time.monotonic() < deadline:
            if self.page.is_closed():
                return False
            try:
                slider = self.page.query_selector(_RAINYUN_SLIDER)
            except Exception:
                return False
            if slider is not None:
                from . import rainyun_slider

                # The ported reference solver is optional and can only help:
                # whatever it did, a still-mounted slider keeps the
                # fail-closed promise, and a vanished one lets the login settle.
                if rainyun_slider.enabled():
                    rainyun_slider.solve(self.page, deadline=deadline)
                try:
                    slider = self.page.query_selector(_RAINYUN_SLIDER)
                except Exception:
                    return False
                if slider is not None:
                    raise CheckinError("needs_verification", "A slider challenge must be completed by a person")
                continue
            if urlsplit(self.page.url).path != self.site.login_path:
                return True
            if not verification:
                try:
                    widget = self.page.query_selector(CAP_WIDGET)
                except Exception:
                    return False
                if widget is not None:
                    verification = True
                    if not self._rainyun_cap(deadline):
                        raise CheckinError("needs_verification", "Human verification did not complete")
                    continue
            self.page.wait_for_timeout(300)
        return False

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
            if (self.site.family in {"sub2api", "sidrune"} and set(json_body) == {"turnstile_token"}
                    and isinstance(token, str) and re.fullmatch(r"[\x21-\x7e]{0,16384}", token)):
                pass
            elif (self.site.family == "sub2api"
                    and set(json_body) == {"cost_type", "idempotency_key", "boost"}
                    and json_body["cost_type"] in {"bonus", "free", "paid", "activity"}
                    and isinstance(json_body["idempotency_key"], str)
                    and re.fullmatch(r"[A-Za-z0-9-]{16,64}", json_body["idempotency_key"])
                    and isinstance(json_body["boost"], bool)):
                pass
            else:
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

    def __init__(self, data_dir: Path, *, headless: bool = True, allow_test_localhost: bool = False,
                 relay=None):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.relay = relay
        self.headless = browser_headless(headless)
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
                channel = browser_channel()
                # The rainyun SPA renders its shell only through its own service
                # worker (observed 2026-12-15); every other family stays blocked.
                workers = "allow" if site.family == "rainyun" else "block"
                context = runtime.chromium.launch_persistent_context(
                    str(profile), headless=headless, chromium_sandbox=browser_sandbox(),
                    service_workers=workers, accept_downloads=False,
                    args=["--disable-background-networking", "--no-first-run", "--disable-session-crashed-bubble"],
                    **({"channel": channel} if channel else {}),
                )
                # Popup initial requests precede the page's popup event and are
                # invisible to page.route(). Guard the context before new pages.
                # The rainyun family is the exception: request interception stalls
                # its service worker registration, so the shell never renders
                # (observed 2026-12-15). Its closed page actions carry the
                # protection instead, and once the service worker controls the
                # page, interception would not see its requests anyway.
                if site.family != "rainyun":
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
                # The rainyun SPA keeps domcontentloaded from ever firing, so
                # that family stops at commit; its page actions poll for state.
                wait = "commit" if site.family == "rainyun" else "domcontentloaded"
                page.goto(site.origin + path, wait_until=wait, timeout=30000)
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
        from . import rainyun_cap

        if site.family == "rainyun" and rainyun_cap.selected():
            with self._cap_session(site) as instance:
                yield instance
            return
        with self._session(site, headless=self.headless, login_mode=False) as instance:
            yield instance

    @contextmanager
    def api_session(self, site: SiteConfig):
        """A Playwright page session even when the site's channel is ChromeDriver.

        The renewal channel rides page-context fetches, which only the
        Playwright transport exposes; the earn-page click may still run on
        the ChromeDriver channel for the same site.
        """
        with self._session(site, headless=self.headless, login_mode=False) as instance:
            yield instance

    @contextmanager
    def _cap_session(self, site: SiteConfig):
        """The earn page through ChromeDriver, on the profile the other channel uses.

        Sharing the profile is what carries a signed-in session across the two
        channels, so a login done in the Playwright window is usable here and the
        reverse. The same guard keeps both from opening it at once.
        """
        from . import rainyun_cap

        _validate_origin(site.origin, self._allow_test_localhost)
        profile = self.data_dir / "browser-profile"
        if profile.is_symlink() or profile.resolve() != profile:
            raise CheckinError("failed", "Dedicated browser profile is not a regular directory")
        with _PROFILE_GUARD:
            if profile in _ACTIVE_PROFILES:
                raise CheckinError("failed", "Dedicated browser profile is already in use")
            _ACTIVE_PROFILES.add(profile)
        instance = None
        try:
            profile.mkdir(parents=True, exist_ok=True, mode=0o700)
            instance = rainyun_cap.CapBrowser(site, profile)
            instance.start()
            instance.open_checkin_page()
            yield instance
        finally:
            released = instance is None or instance.close()
            if released:
                with _PROFILE_GUARD:
                    _ACTIVE_PROFILES.discard(profile)
            else:
                raise CheckinError("failed", "Dedicated browser did not close safely")

    def login(self, site: SiteConfig, *, timeout: int = 300) -> Identity:
        if type(timeout) is not int or not 1 <= timeout <= 3600:
            raise ValueError("Invalid login timeout")
        if site.login_method not in {"manual", "linuxdo", "github", "rainyun-auto", "sub2api-auto"}:
            raise ValueError("Unsupported login method")
        with self._session(site, headless=False, login_mode=True) as instance:
            deadline = time.monotonic() + timeout
            if site.login_method == "rainyun-auto":
                # Password login first; a slider, a changed form or a rejected
                # password leaves the open window for the person to finish.
                try:
                    instance.auto_login()
                    instance.open_checkin_page()
                except CheckinError:
                    pass
            elif site.login_method == "sub2api-auto":
                # One environment-credential attempt; a rejected password or a
                # missing pair leaves the open window for the person to finish.
                try:
                    instance.sub2api_auto_login()
                except CheckinError:
                    pass
            elif site.login_method != "manual":
                instance._select_provider(site.login_method, deadline=min(deadline, time.monotonic() + 5))
            if self.relay is not None and site.login_surface == "daily":
                return self._login_via_relay(site, instance, timeout, deadline)
            return instance._wait_identity(timeout, deadline=deadline)

    def _login_via_relay(self, site: SiteConfig, instance, timeout: int, deadline: float) -> Identity:
        """OAuth in the user's daily browser; the callback lands in this page.

        The relay only moves the authorization URL and the provider's callback
        URL. The code-for-session exchange, the identity check, and the binding
        all still happen inside this tool-owned browser page.
        """
        from .relay import RelayError

        try:
            ticket = self.relay.begin(site.origin + site.login_path,
                                      site_id=site.id, site_origin=site.origin,
                                      site_login_path=site.login_path, mode="site")
            callback = self.relay.wait(ticket, max(1, deadline - time.monotonic()))
        except (RelayError, TimeoutError) as error:
            raise CheckinError("needs_login", str(error)) from None
        if not isinstance(callback, str) or not callback.startswith(site.origin):
            raise CheckinError("needs_login", "The relayed login did not return a site callback")
        try:
            instance.page.goto(callback, wait_until="domcontentloaded", timeout=30000)
        except Exception:
            raise CheckinError("needs_login", "The relayed callback could not be opened") from None
        try:
            return instance._wait_identity(timeout, deadline=deadline)
        finally:
            self.relay.finish(ticket, True, "Login relay completed")
