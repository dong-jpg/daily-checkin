"""A local login relay between the tool's site page and the user's daily browser.

The daily browser never receives credentials from this tool, and this tool never
reads the daily browser's cookies. The helper extension completes OAuth (or a
site login) in the user's own browser profile and posts the resulting callback
URL (or site session) back here, keyed by a one-shot high-entropy ticket that
lives only in the helper page's URL fragment.
"""

import hashlib
import hmac
import re
import secrets
import subprocess
import threading
import time
from urllib.parse import urlsplit

_TICKET_SHAPE = re.compile(r"[A-Za-z0-9_-]{40,100}")
_CLIENT_SHAPE = re.compile(r"[A-Za-z0-9_-]{32,100}")
JOB_TTL = 360.0
MAX_JOBS = 128
# The callback URL must repeat the authorization's state exactly once and may
# only carry the provider's standard response parameters.
_CALLBACK_QUERY_KEYS = {"code", "state", "error", "error_description", "scope", "iss"}
_CREDENTIAL_FIELDS = {"uid", "token", "refresh_token"}

HEARTBEAT = 0.25


class RelayError(ValueError):
    """A safe, user-facing relay failure; never includes raw browser data."""


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _validate_callback(callback: object) -> str:
    if not isinstance(callback, str) or len(callback) > 8192:
        raise RelayError("授权回调无效")
    parsed = urlsplit(callback)
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment:
        raise RelayError("授权回调无效")
    if not parsed.netloc:
        raise RelayError("授权回调无效")
    query = parsed.query.split("&") if parsed.query else []
    keys = [pair.partition("=")[0] for pair in query]
    if keys.count("state") != 1:
        raise RelayError("授权回调缺少唯一的状态参数")
    if any(key not in _CALLBACK_QUERY_KEYS for key in keys):
        raise RelayError("授权回调参数不在允许范围内")
    return callback


def _validate_credentials(value: object) -> dict:
    if not isinstance(value, dict):
        raise RelayError("登录状态回传无效")
    if set(value) - _CREDENTIAL_FIELDS:
        raise RelayError("登录状态回传字段不在允许范围内")
    uid, token = value.get("uid"), value.get("token")
    if not isinstance(uid, str) or not uid.isdigit() or not 1 <= len(uid) <= 32:
        raise RelayError("登录状态回传的账号无效")
    if not isinstance(token, str) or not 1 <= len(token) <= 16384 or any(c in token for c in "\r\n\0"):
        raise RelayError("登录状态回传的凭证无效")
    refresh = value.get("refresh_token")
    if refresh is not None and (not isinstance(refresh, str) or len(refresh) > 16384
                                or any(c in refresh for c in "\r\n\0")):
        raise RelayError("登录状态回传的凭证无效")
    return {"uid": uid, "token": token, **({"refresh_token": refresh} if refresh else {})}


def default_launcher(browser, url):
    parsed = urlsplit(url)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1":
        raise RelayError("登录助手只能连接本机工作台")
    subprocess.Popen([browser["binary"], url], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def discover_browsers():
    """Best-effort Edge/Chrome discovery; only paths and names, no profile data."""
    import sys
    candidates = []
    if sys.platform == "win32":
        import os
        local = os.environ.get("LOCALAPPDATA", "")
        program_files = os.environ.get("PROGRAMFILES", "")
        for name, relative in (("edge", os.path.join(program_files, "Microsoft", "Edge", "Application", "msedge.exe")),
                               ("chrome", os.path.join(program_files, "Google", "Chrome", "Application", "chrome.exe")),
                               ("chrome", os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"))):
            if relative and os.path.isfile(relative):
                candidates.append({"id": name, "name": "Microsoft Edge" if name == "edge" else "Google Chrome",
                                   "binary": relative})
    return candidates[:1] or [{"id": "chrome", "name": "Google Chrome", "binary": "chrome"}]


class LoginRelay:
    def __init__(self, *, base_url="http://127.0.0.1:8769", launcher=default_launcher,
                 clock=time.monotonic, sleep=None, browser=None):
        self.base_url = base_url.rstrip("/")
        self.launcher = launcher
        self.clock = clock
        self.sleep = sleep
        self.browser = browser
        self.lock = threading.RLock()
        self.jobs = {}
        self.closed = False

    def _browser(self):
        return self.browser or discover_browsers()[0]

    def _get(self, ticket):
        if not isinstance(ticket, str) or not _TICKET_SHAPE.fullmatch(ticket):
            raise RelayError("登录请求无效或已过期，请从界面重新发起")
        job = self.jobs.get(_digest(ticket))
        if not job or self.clock() > job["expires"] or self.closed:
            raise RelayError("本次登录已过期，请从界面重新发起")
        return job

    def begin(self, authorization_url, *, site_id, site_origin, site_login_path, mode="oauth"):
        """Open the daily browser at the helper page; returns the one-shot ticket."""
        if mode not in ("oauth", "site"):
            raise RelayError("中继模式无效")
        if not isinstance(authorization_url, str) or len(authorization_url) > 8192:
            raise RelayError("授权地址无效")
        browser = self._browser()
        ticket = secrets.token_urlsafe(32)
        with self.lock:
            now = self.clock()
            self.jobs = {key: job for key, job in self.jobs.items() if job["expires"] > now}
            if self.closed or len(self.jobs) >= MAX_JOBS:
                raise RelayError("浏览器登录队列暂不可用")
            self.jobs[_digest(ticket)] = {
                "site_id": site_id, "mode": mode, "authorization_url": authorization_url,
                "site_origin": site_origin, "site_login_path": site_login_path,
                "expires": now + JOB_TTL, "client": "", "callback": None, "credentials": None,
                "status": "waiting_helper", "message": "请在所选浏览器安装或启用登录助手",
                "event": threading.Event(),
            }
        try:
            self.launcher(browser, f"{self.base_url}/browser-login.html#{ticket}")
        except (OSError, ValueError) as error:
            self.finish(ticket, False, "所选浏览器未能打开，请重试或改用专用浏览器")
            raise RelayError("所选浏览器未能打开，请重试或改用专用浏览器") from error
        return ticket

    def dispatch(self, action, ticket, payload=None):
        payload = payload or {}
        with self.lock:
            job = self._get(ticket)
            if action == "state":
                return {"status": job["status"], "message": job["message"],
                        "expires_in": max(0, int(job["expires"] - self.clock()))}
            if action == "claim":
                client = payload.get("client", "")
                if not isinstance(client, str) or not _CLIENT_SHAPE.fullmatch(client):
                    raise RelayError("浏览器助手会话标识无效")
                if job["status"] not in ("waiting_helper", "authorizing"):
                    raise RelayError("本次登录已经处理，请返回界面")
                digest = _digest(client)
                if job["client"] and not hmac.compare_digest(job["client"], digest):
                    raise RelayError("本次登录已由另一浏览器接管，请重新发起")
                job["client"] = digest
                job["status"] = "authorizing"
                job["message"] = ("在所选浏览器完成登录，已有登录状态会直接复用" if job["mode"] == "site"
                                  else "在所选浏览器完成第三方授权，已有登录状态会直接复用")
                return {"mode": job["mode"], "authorization_url": job["authorization_url"],
                        "expires_in": max(0, int(job["expires"] - self.clock()))}
            if action not in ("callback", "cancel", "credentials"):
                raise RelayError("无法识别浏览器助手操作")
            client = payload.get("client", "")
            if (not isinstance(client, str) or not job["client"]
                    or not hmac.compare_digest(job["client"], _digest(client))):
                raise RelayError("浏览器助手会话不匹配")
            if action == "cancel":
                if job["status"] in ("waiting_helper", "authorizing"):
                    job["status"] = "cancelled"
                    job["message"] = "浏览器登录已取消"
                    job["event"].set()
                return {"ok": True}
            if action == "credentials":
                if job["mode"] != "site":
                    raise RelayError("此登录不支持网站登录状态回传")
                if job["status"] != "authorizing":
                    raise RelayError("本次登录已结束或取消")
                credentials = _validate_credentials(payload.get("credentials"))
                if job["credentials"]:
                    if job["credentials"] == credentials:
                        return {"ok": True}
                    raise RelayError("本次登录已收到其他账号的登录状态")
                job["credentials"] = credentials
                job["status"] = "verifying"
                job["message"] = "登录状态已回传，正在核验对应的网站账号"
                job["event"].set()
                return {"ok": True}
            # action == "callback"
            callback = _validate_callback(payload.get("callback"))
            if job["mode"] != "oauth":
                raise RelayError("此登录不支持授权回调回传")
            if job["status"] != "authorizing":
                raise RelayError("本次登录已结束或取消")
            if job["callback"]:
                if hmac.compare_digest(job["callback"], callback):
                    return {"ok": True}
                raise RelayError("本次授权已收到其他回调")
            job["callback"] = callback
            job["status"] = "verifying"
            job["message"] = "授权已收到，正在核验对应的网站账号"
            job["event"].set()
            return {"ok": True}

    def wait(self, ticket, timeout, *, on_status=None):
        """Block until the daily browser reports back; returns callback or credentials."""
        deadline = self.clock() + timeout
        previous = None
        while self.clock() < deadline:
            with self.lock:
                job = self._get(ticket)
                if job["status"] == "cancelled":
                    raise RelayError(job["message"])
                if job["callback"]:
                    return job["callback"]
                if job["credentials"]:
                    return job["credentials"]
                event, message = job["event"], job["message"]
            if message != previous:
                if on_status:
                    on_status(message)
                previous = message
            if self.sleep is not None:
                # Test hook: advance the injected clock instead of wall time.
                self.sleep(HEARTBEAT)
            else:
                # Real clock: wake on the event, or re-check the deadline.
                event.wait(min(HEARTBEAT, max(0.01, deadline - self.clock())))
        raise TimeoutError("等待浏览器登录超时，请重新发起")

    def finish(self, ticket, success, message=""):
        with self.lock:
            try:
                job = self._get(ticket)
            except RelayError:
                return
            job["status"] = "done" if success else "error"
            job["message"] = message or job["message"]
            job["expires"] = min(job["expires"], self.clock() + 90)
            job["event"].set()

    def close(self):
        with self.lock:
            self.closed = True
            for job in self.jobs.values():
                job["event"].set()
