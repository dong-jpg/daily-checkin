"""Receipt-oriented site protocols; response bodies are never user-facing text."""

import math
import re
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import CheckinError, HttpResponse, Identity, Observation, SiteConfig, Transport

_FAMILIES = {"newapi", "anyrouter", "sub2api", "sidrune", "welfare", "agentrouter", "rainyun",
             "altare"}
_MESSAGES = {
    "due": "No check-in receipt was found for this day.",
    "already": "The site confirmed a check-in for this day.",
    "success": "The site confirmed the check-in.",
    "needs_login": "The site requires a verified login.",
    "needs_verification": "The site requires human verification.",
    "identity_mismatch": "The site account does not match the bound account.",
    "rate_limited": "The site is rate limiting requests.",
    "unsupported": "This site operation is not supported or is disabled.",
    "failed": "The read-only site request could not be completed.",
    "uncertain": "The site response could not establish a check-in receipt.",
}
_DATE_FIELDS = ("day", "today", "date", "checkin_date", "check_in_date")
_TIME_FIELDS = ("created_at", "checkin_at")
_ALREADY = "\u4eca\u65e5\u5df2\u7b7e\u5230"
_ANY_ALREADY = {_ALREADY, "\u4eca\u5929\u5df2\u7ecf\u7b7e\u5230"}
_WELFARE_ALREADY = {
    _ALREADY + ",\u660e\u5929\u518d\u6765\u5427",
    _ALREADY + "\uff0c\u660e\u5929\u518d\u6765\u5427",
}
_ANY_SUCCESS = re.compile(
    r"(?:\u4eca\u65e5)?\u7b7e\u5230\u6210\u529f(?:[!\uff01\u3002]|[\uff0c,:\uff1a][^\r\n]*)?"
)
_LOG_PREFIX = "\u6bcf\u65e5\u7b7e\u5230\u6210\u529f"


def _observation(state: str, day: str | None, *, reward=None, retry_after=None) -> Observation:
    return Observation(state, _MESSAGES[state], day, reward, "quota", retry_after)


def _error(state: str, retry_after=None) -> CheckinError:
    if type(retry_after) is not int or retry_after <= 0:
        retry_after = None
    elif retry_after > 2**31 - 1:
        retry_after = 2**31 - 1
    return CheckinError(state, _MESSAGES[state], retry_after)


def _validate_day(day: str) -> None:
    try:
        if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
            raise ValueError
    except (ValueError, TypeError):
        raise _error("uncertain") from None


def _uid(value: object) -> str | None:
    if type(value) is int:
        return str(value) if 0 < value <= 2**63 - 1 else None
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
        if value.isdecimal() and (int(value) <= 0 or value != str(int(value))):
            return None
        return value
    return None


def _retry_after(response: HttpResponse) -> int | None:
    for name, value in response.headers.items():
        if name.lower() != "retry-after" or not isinstance(value, str):
            continue
        if re.fullmatch(r"[0-9]{1,10}", value):
            return min(2**31 - 1, max(1, int(value)))
        try:
            stamp = parsedate_to_datetime(value)
            if stamp.tzinfo is not None:
                seconds = math.ceil((stamp - datetime.now(timezone.utc)).total_seconds())
                return min(2**31 - 1, max(1, seconds))
        except (ValueError, TypeError, OverflowError):
            return None
    return None


def _json_object(response: HttpResponse) -> dict | None:
    mime = response.content_type.partition(";")[0].strip().lower()
    if (mime == "application/json" or mime.endswith("+json")) and isinstance(response.data, dict):
        return response.data
    return None


def _is_challenge(response: HttpResponse) -> bool:
    if any(name.lower() == "cf-mitigated" and str(value).lower() == "challenge"
           for name, value in response.headers.items()):
        return True
    if "html" in response.content_type.lower() and isinstance(response.data, str):
        body = response.data.lower()
        return any(marker in body for marker in ("cf-chl-", "cf-turnstile", "challenge-platform"))
    return False


def _response_problem(response: HttpResponse, day: str | None) -> Observation | None:
    if type(response.status) is not int:
        return _observation("uncertain", day)
    if response.status == 429:
        return _observation("rate_limited", day, retry_after=_retry_after(response))
    if response.status == 401 or 300 <= response.status < 400:
        return _observation("needs_login", day)
    if _is_challenge(response):
        return _observation("needs_verification", day)
    if response.status in {403, 404, 405}:
        return _observation("unsupported", day)
    # Welfare's documented "already" response is HTTP 400, parsed separately.
    if response.status != 200 and response.status != 400:
        return _observation("uncertain", day)
    body = _json_object(response)
    if body is None:
        return _observation("uncertain", day)
    code = body.get("code")
    if type(code) is int and code in {401, 403, 429}:
        state = {401: "needs_login", 403: "unsupported", 429: "rate_limited"}[code]
        return _observation(state, day, retry_after=_retry_after(response) if code == 429 else None)
    if isinstance(code, str):
        state = {
            "UNAUTHORIZED": "needs_login", "AUTH_REQUIRED": "needs_login",
            "FORBIDDEN": "unsupported", "CHECKIN_DISABLED": "unsupported",
            "RATE_LIMITED": "rate_limited", "TURNSTILE_REQUIRED": "needs_verification",
            "CAPTCHA_REQUIRED": "needs_verification",
        }.get(code.upper())
        if state:
            return _observation(state, day, retry_after=_retry_after(response) if state == "rate_limited" else None)
    message = body.get("message")
    if isinstance(message, str) and any(word in message.lower() for word in (
        "turnstile", "captcha", "human verification", "\u4eba\u673a\u9a8c\u8bc1",
    )):
        return _observation("needs_verification", day)
    return None


def adapter_for(site: SiteConfig, transport: Transport):
    """Rainyun drives the page; every other family is a registered HTTP route."""
    if site.family == "rainyun":
        from .rainyun import RainyunAdapter

        return RainyunAdapter(site, transport)
    if site.family == "altare":
        from .altare import AltareAdapter

        return AltareAdapter(site, transport)
    return SiteAdapter(site, transport)


class SiteAdapter:
    def __init__(self, site: SiteConfig, transport: Transport):
        self.site = site
        self.transport = transport
        self._identity_uid = None
        try:
            self._zone = ZoneInfo(site.timezone)
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise _error("unsupported") from None

    def _request(self, method, path, *, json_body=None) -> HttpResponse:
        failure_state = "failed" if method == "GET" else "uncertain"
        try:
            response = self.transport.request(method, path, json_body=json_body)
        except CheckinError as error:
            state = error.state if error.state in _MESSAGES else failure_state
            if state == "failed" and method != "GET":
                state = "uncertain"
            raise _error(state, error.retry_after) from None
        except Exception:
            raise _error(failure_state) from None
        if not isinstance(response, HttpResponse):
            raise _error(failure_state)
        return response

    def _envelope_ok(self, body: dict) -> bool:
        if self.site.family in {"sub2api", "sidrune"}:
            return type(body.get("code")) is int and body["code"] == 0 and body.get("success") is not False
        return body.get("success") is True and ("code" not in body or type(body["code"]) is int and body["code"] == 0)

    def _assert_uid(self, data: dict, *, identity=False) -> str | None:
        if identity and "id" not in data:
            return None
        keys = ("id", "user_id", "uid") if identity else ("user_id", "uid")
        uid = None
        for key in keys:
            if key not in data:
                continue
            candidate = _uid(data[key])
            if candidate is None:
                raise _error("uncertain")
            expected = self.site.expected_uid or self._identity_uid
            if expected is not None and candidate != expected:
                raise _error("identity_mismatch")
            if uid is not None and uid != candidate:
                raise _error("identity_mismatch")
            uid = candidate
        return uid

    def _auto_login(self) -> bool:
        """One environment-credential login, attempted at most once per session."""
        if self.site.family != "sub2api" or self.site.login_method != "sub2api-auto":
            return False
        from . import sub2api_login

        if not sub2api_login.configured(self.site.id):
            return False
        action = getattr(self.transport, "sub2api_auto_login", None)
        if action is None:
            return False
        try:
            return action() == "logged_in"
        except Exception:
            return False

    def identity(self) -> Identity:
        if self.site.family not in _FAMILIES:
            raise _error("unsupported")
        path = self.site.user_path
        if self.site.family == "sub2api":
            path += "?" + urlencode({"timezone": self.site.timezone})
        response = self._request("GET", path)
        problem = _response_problem(response, None)
        if problem:
            # An expired session is the normal case after days of idle; one
            # credential login from the environment may bring it back, and a
            # failure leaves the needs_login verdict untouched.
            if problem.state == "needs_login" and self._auto_login():
                response = self._request("GET", path)
                problem = _response_problem(response, None)
            if problem:
                raise _error(problem.state, problem.retry_after)
        body = _json_object(response)
        if response.status != 200 or not self._envelope_ok(body):
            raise _error("needs_login")
        data = body.get("data")
        if self.site.family == "welfare" and isinstance(data, dict):
            data = data.get("user")
        if not isinstance(data, dict):
            raise _error("uncertain")
        uid = self._assert_uid(data, identity=True)
        if uid is None:
            raise _error("uncertain")
        self._assert_uid(data)
        self._identity_uid = uid
        return Identity(uid)

    def _timestamp_day(self, value: object) -> str | None:
        try:
            if type(value) in (int, float) and math.isfinite(value) and value > 0:
                stamp = datetime.fromtimestamp(value, self._zone)
            elif isinstance(value, str):
                stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    return None
                stamp = stamp.astimezone(self._zone)
            else:
                return None
            return stamp.date().isoformat()
        except (ValueError, TypeError, OverflowError, OSError):
            return None

    def _dates_match(self, data: dict, day: str, *, allow_null=False) -> bool:
        for key in _DATE_FIELDS + _TIME_FIELDS:
            if key not in data or allow_null and data[key] is None:
                continue
            if key in _TIME_FIELDS:
                if self._timestamp_day(data[key]) != day:
                    return False
            elif data[key] != day:
                return False
        return True

    def _day_bounds(self, day: str) -> tuple[int, int]:
        try:
            parsed = date.fromisoformat(day)
            start = datetime.combine(parsed, datetime.min.time(), self._zone)
            end = datetime.combine(parsed + timedelta(days=1), datetime.min.time(), self._zone)
            return int(start.timestamp()), int(end.timestamp()) - 1
        except (ValueError, OverflowError, OSError):
            raise _error("unsupported") from None

    def _status_path(self, day: str) -> str:
        path = self.site.status_path
        if self.site.family == "newapi":
            return path + "?" + urlencode({"month": day[:7]})
        if self.site.family == "sub2api":
            return path + "?" + urlencode({"timezone": self.site.timezone})
        if self.site.family == "sidrune":
            return path + "?" + urlencode({"page": 1, "page_size": 20, "type": "checkin",
                                           "start_date": day, "end_date": day})
        if self.site.family == "agentrouter":
            start, end = self._day_bounds(day)
            return path + "?" + urlencode({"type": 4, "p": 0, "page_size": 20,
                                           "start_timestamp": start, "end_timestamp": end})
        return path

    def status(self, day: str) -> Observation:
        _validate_day(day)
        if self.site.family not in _FAMILIES:
            return _observation("unsupported", day)
        if self.site.family == "anyrouter":
            return Observation("due", "This site has no read-only check-in status endpoint.", day)
        if not self.site.status_path:
            return _observation("unsupported", day)
        response = self._request("GET", self._status_path(day))
        problem = _response_problem(response, day)
        if problem:
            return problem
        body = _json_object(response)
        if response.status != 200 or not self._envelope_ok(body):
            return _observation("uncertain", day)
        data = body.get("data")
        if not isinstance(data, dict):
            return _observation("uncertain", day)
        self._assert_uid(body)
        self._assert_uid(data)
        if data.get("enabled") is False or data.get("checkin_enabled") is False:
            return _observation("unsupported", day)
        if not self._dates_match(body, day):
            return _observation("uncertain", day)
        if self.site.family == "newapi":
            return self._newapi_status(data, day)
        if self.site.family == "sub2api":
            return self._sub2api_result(data, day, submitting=False)
        if self.site.family == "welfare":
            return self._welfare_result(data, day, submitting=False)
        return self._records_status(data, day)

    def _newapi_status(self, data: dict, day: str) -> Observation:
        stats = data.get("stats")
        if not self._dates_match(data, day) or not isinstance(stats, dict) or not self._dates_match(stats, day):
            return _observation("uncertain", day)
        records = stats.get("records")
        checked = stats.get("checked_in_today")
        if not isinstance(records, list) or type(checked) is not bool:
            return _observation("uncertain", day)
        found = False
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("checkin_date"), str):
                return _observation("uncertain", day)
            record_day = record["checkin_date"]
            try:
                if date.fromisoformat(record_day).isoformat() != record_day or record_day > day:
                    return _observation("uncertain", day)
            except ValueError:
                return _observation("uncertain", day)
            self._assert_uid(record)
            if not self._dates_match(record, record_day):
                return _observation("uncertain", day)
            if record["checkin_date"] == day:
                found = True
        if checked is True and found:
            return _observation("already", day)
        if checked is False and not found:
            return _observation("due", day)
        return _observation("uncertain", day)

    def _sub2api_result(self, data: dict, day: str, *, submitting: bool) -> Observation:
        checked = data.get("checked_in_today")
        if not self._dates_match(data, day, allow_null=checked is False):
            return _observation("uncertain", day)
        if checked is False and not submitting:
            return _observation("due", day)
        if checked is not True or data.get("check_in_date") != day:
            return _observation("uncertain", day)
        if not submitting or data.get("already_checked_in") is True:
            return _observation("already", day)
        if data.get("already_checked_in") is False:
            return self._success(data, day)
        return _observation("uncertain", day)

    def _welfare_result(self, data: dict, day: str, *, submitting: bool) -> Observation:
        if not self._dates_match(data, day) or data.get("today") != day:
            return _observation("uncertain", day)
        if data.get("checked_today") is True:
            return self._success(data, day) if submitting else _observation("already", day)
        if data.get("checked_today") is False and not submitting:
            return _observation("due", day)
        return _observation("uncertain", day)

    def _records_status(self, data: dict, day: str) -> Observation:
        if not self._dates_match(data, day):
            return _observation("uncertain", day)
        items = data.get("items")
        if not isinstance(items, list) or len(items) > 20:
            return _observation("uncertain", day)
        malformed = False
        found = False
        start, end = self._day_bounds(day)
        for item in items:
            if not isinstance(item, dict):
                malformed = True
                continue
            self._assert_uid(item)
            if self.site.family == "sidrune":
                if item.get("type") != "checkin" or not isinstance(item.get("created_at"), str):
                    malformed = True
                    continue
                relevant = True
            else:
                stamp = item.get("created_at")
                if (type(item.get("type")) is not int or not isinstance(item.get("content"), str)
                        or type(stamp) not in (int, float) or not start <= stamp <= end):
                    malformed = True
                    continue
                relevant = item["type"] == 4 and item["content"].startswith(_LOG_PREFIX)
            stamp_day = self._timestamp_day(item.get("created_at"))
            if stamp_day != day or not self._dates_match(item, day):
                malformed = True
            elif relevant and stamp_day == day:
                found = True
        if found and not malformed:
            return _observation("already", day)
        # No receipt is not evidence of "due" when the queried page is incomplete.
        total = data.get("total")
        complete = (type(total) is int and total == len(items)) if total is not None else len(items) < 20
        return _observation("due" if complete and not malformed else "uncertain", day)

    def _success(self, data: dict, day: str) -> Observation:
        reward = data.get("quota_awarded")
        if "quota_awarded" in data and (type(reward) not in (int, float) or not 0 <= reward <= 2**63 - 1
                                       or not math.isfinite(reward)):
            return _observation("uncertain", day)
        return _observation("success", day, reward=reward)

    def interpret_submit(self, response: HttpResponse, day: str) -> Observation:
        return self._interpret_submit(response, day, undated_day=self._current_day())

    def _interpret_submit(self, response: HttpResponse, day: str, *, undated_day: str | None) -> Observation:
        _validate_day(day)
        if self.site.family not in _FAMILIES:
            return _observation("unsupported", day)
        problem = _response_problem(response, day)
        if problem:
            return problem
        body = _json_object(response)
        data = body.get("data")
        if data is not None and not isinstance(data, dict):
            return _observation("uncertain", day)
        data = data or {}
        self._assert_uid(body)
        self._assert_uid(data)
        if self.site.family == "agentrouter":
            self._assert_uid(data, identity=True)
        if not self._dates_match(body, day) or not self._dates_match(data, day):
            return _observation("uncertain", day)
        dated = any(key in value for value in (body, data) for key in _DATE_FIELDS + _TIME_FIELDS)
        can_attribute_day = dated or undated_day == day
        if data.get("enabled") is False or data.get("checkin_enabled") is False:
            return _observation("unsupported", day)
        family = self.site.family
        message = body.get("message")
        message = message.strip() if isinstance(message, str) else ""
        if type(body.get("success")) is bool:
            if family == "welfare" and response.status == 400 and message in _WELFARE_ALREADY:
                return _observation("already" if can_attribute_day else "uncertain", day)
            if response.status == 200 and (family == "newapi" and message == _ALREADY
                                           or family == "anyrouter" and message in _ANY_ALREADY):
                return _observation("already" if can_attribute_day else "uncertain", day)
        if response.status != 200 or not self._envelope_ok(body):
            return _observation("uncertain", day)
        if family == "newapi":
            if data.get("checkin_date") == day:
                return self._success(data, day)
        elif family == "anyrouter":
            if _ANY_SUCCESS.fullmatch(message) and can_attribute_day:
                return self._success(data, day)
        elif family == "sub2api":
            return self._sub2api_result(data, day, submitting=True)
        elif family == "welfare":
            return self._welfare_result(data, day, submitting=True)
        elif family == "agentrouter":
            if message != "bind" and data.get("checked_in") is True and can_attribute_day:
                if not (self.site.expected_uid or self._identity_uid):
                    return _observation("needs_login", day)
                if self._assert_uid(data, identity=True) is not None:
                    return self._success(data, day)
        # Sidrune is verified from dated welfare records, not an invented POST schema.
        return _observation("uncertain", day)

    def submit(self, day: str, *, token: str | None = None) -> Observation:
        _validate_day(day)
        family = self.site.family
        if family not in _FAMILIES or not self.site.enabled:
            return _observation("unsupported", day)
        if not self.site.expected_uid:
            return _observation("needs_login", day)
        path = self.site.checkin_path
        if token is not None:
            if not isinstance(token, str) or not 0 < len(token) <= 32768 or any(
                char.isspace() or ord(char) < 32 or ord(char) == 127 for char in token
            ):
                raise _error("needs_verification")
            if family == "newapi" and path == "/api/user/checkin":
                path += "?" + urlencode({"turnstile": token})
            elif family not in {"sub2api", "sidrune"}:
                return _observation("unsupported", day)
        if family == "agentrouter":
            return self._submit_login(day)
        body = {"turnstile_token": token or ""} if family in {"sub2api", "sidrune"} else {}
        started_day = self._current_day()
        response = self._request("POST", path, json_body=body)
        completed_day = self._current_day()
        undated_day = day if started_day == completed_day == day else None
        result = self._interpret_submit(response, day, undated_day=undated_day)
        if family in {"sidrune", "welfare"} and result.state == "uncertain" and response.status == 200:
            envelope = _json_object(response)
            if envelope is not None and self._envelope_ok(envelope):
                status = self.status(day)
                if status.state == "already":
                    return status
        return result

    def _submit_login(self, day: str) -> Observation:
        status = self.status(day)
        if status.state != "due":
            return status
        if self.site.login_method not in {"github", "linuxdo"}:
            return _observation("unsupported", day)
        started_day = self._current_day()
        if started_day != day:
            return _observation("uncertain", day)
        try:
            response = self.transport.fresh_login(self.site.login_method)
        except CheckinError as error:
            state = error.state if error.state in _MESSAGES and error.state != "failed" else "uncertain"
            raise _error(state, error.retry_after) from None
        except Exception:
            raise _error("uncertain") from None
        completed_day = self._current_day()
        undated_day = day if started_day == completed_day == day else None
        result = self._interpret_submit(response, day, undated_day=undated_day)
        if result.state == "uncertain" and undated_day is not None:
            status = self.status(day)
            if status.state == "already":
                return status
        return result

    def _current_day(self) -> str:
        return datetime.now(self._zone).date().isoformat()
