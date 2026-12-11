"""Altare daily rewards as a registered HTTP route family.

The console keeps its bearer token in localStorage ("manhattan_token"); the
dedicated browser session hands it to the page fetch channel, so no token is
ever read, stored or passed by this module. A reward is claimed once per person
per UTC day, on one team the account owns, so the adapter resolves the team
list first and only considers teams whose role is "owner". The daily status
body ("daily": {"canClaim": ...}) is the only receipt this family accepts.
"""

import re
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .adapters import _MESSAGES, _error, _json_object, _response_problem, _uid, _validate_day
from .models import CheckinError, Identity, Observation

#: Teams are listed once per run; more than this is not a shape the console shows.
MAX_TEAMS = 20
#: The claim is per team, so the tenant segment is validated before any request.
TENANT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
#: The site config holds these as templates; the tenant is never from config.
TENANT_PLACEHOLDER = "{tenant}"
#: The team list is not a site route in SiteConfig, so it is a fixed path here.
TEAMS_PATH = "/api/tenants"
REWARD_UNIT = "cents"


def _observation(state: str, day: str | None, *, reward=None, retry_after=None) -> Observation:
    return Observation(state, _MESSAGES[state], day, reward, REWARD_UNIT, retry_after)


def tenant_path(template: str, tenant: str) -> str:
    """Substitute exactly one validated tenant segment into a configured route."""
    if not isinstance(template, str) or template.count(TENANT_PLACEHOLDER) != 1:
        raise _error("unsupported")
    if not isinstance(tenant, str) or not TENANT_ID.fullmatch(tenant):
        raise _error("uncertain")
    return template.replace(TENANT_PLACEHOLDER, tenant)


def daily_object(body: dict) -> dict | None:
    """The console returns {"daily": {...}}; accept a data envelope too."""
    candidate = body.get("daily")
    if isinstance(candidate, dict) and "canClaim" in candidate:
        return candidate
    data = body.get("data")
    if isinstance(data, dict):
        if "canClaim" in data:
            return data
        nested = data.get("daily")
        if isinstance(nested, dict):
            return nested
    return None


def reward_cents(body: dict) -> int | None:
    data = body.get("data")
    candidates = [body, body.get("daily"), data, data.get("daily") if isinstance(data, dict) else None]
    for candidate in candidates:
        if isinstance(candidate, dict) and "totalRewardCents" in candidate:
            value = candidate["totalRewardCents"]
            return value if type(value) is int and 0 <= value <= 2**53 - 1 else None
    return None


class AltareAdapter:
    def __init__(self, site, transport):
        self.site = site
        self.transport = transport
        self._identity_uid = None
        self._claim_tenant = None
        try:
            self._zone = ZoneInfo(site.timezone)
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise _error("unsupported") from None

    def _request(self, method: str, path: str):
        failure_state = "failed" if method == "GET" else "uncertain"
        try:
            response = self.transport.request(
                method, path, json_body={} if method == "POST" else None)
        except CheckinError as error:
            state = error.state if error.state in _MESSAGES else failure_state
            if state == "failed" and method != "GET":
                state = "uncertain"
            raise _error(state, error.retry_after) from None
        except Exception:
            raise _error(failure_state) from None
        if response is None or not hasattr(response, "status"):
            raise _error(failure_state)
        return response

    def identity(self) -> Identity:
        response = self._request("GET", self.site.user_path)
        problem = _response_problem(response, None)
        if problem:
            raise _error(problem.state, problem.retry_after)
        body = _json_object(response)
        if response.status != 200 or not isinstance(body, dict):
            raise _error("needs_login")
        user = body.get("user")
        if not isinstance(user, dict):
            raise _error("uncertain")
        if user.get("emailVerified") is False:
            raise _error("needs_verification")
        uid = _uid(user.get("id"))
        if uid is None:
            raise _error("uncertain")
        if self.site.expected_uid is not None and uid != str(self.site.expected_uid):
            raise _error("identity_mismatch")
        self._identity_uid = uid
        return Identity(uid)

    def _owned_teams(self, day: str):
        response = self._request("GET", TEAMS_PATH)
        problem = _response_problem(response, day)
        if problem:
            return problem
        body = _json_object(response)
        if response.status != 200 or not isinstance(body, dict):
            return _observation("uncertain", day)
        items = body.get("items")
        if not isinstance(items, list):
            return _observation("uncertain", day)
        # Only owned teams matter; rows the account merely belongs to are not
        # this adapter's business and must not block its own team's claim.
        teams = []
        for item in items:
            if not isinstance(item, dict) or item.get("role") != "owner":
                continue
            tenant = item.get("id")
            if not isinstance(tenant, str) or not TENANT_ID.fullmatch(tenant):
                return _observation("uncertain", day)
            if tenant not in teams:
                teams.append(tenant)
            if len(teams) > MAX_TEAMS:
                return _observation("uncertain", day)
        return teams

    def _daily(self, tenant: str, day: str):
        path = tenant_path(self.site.status_path, tenant)
        response = self._request("GET", path)
        problem = _response_problem(response, day)
        if problem:
            return problem
        body = _json_object(response)
        if response.status != 200 or not isinstance(body, dict):
            return _observation("uncertain", day)
        daily = daily_object(body)
        if daily is None or type(daily.get("canClaim")) is not bool:
            return _observation("uncertain", day)
        return daily

    def status(self, day: str) -> Observation:
        _validate_day(day)
        if not self.site.enabled or self.site.family != "altare":
            return _observation("unsupported", day)
        self._claim_tenant = None
        teams = self._owned_teams(day)
        if isinstance(teams, Observation):
            return teams
        if not teams:
            return _observation("unsupported", day)
        problem = None
        for tenant in teams:
            daily = self._daily(tenant, day)
            if isinstance(daily, Observation):
                # One unreadable team must not hide another team's due claim.
                problem = problem or daily
                continue
            if daily.get("canClaim") is True:
                self._claim_tenant = tenant
                return _observation("due", day)
        if problem is not None:
            # "already" needs every owned team to have been read.
            return problem
        return _observation("already", day)

    def submit(self, day: str, *, token: str | None = None) -> Observation:
        _validate_day(day)
        if not self.site.enabled:
            return _observation("unsupported", day)
        if token is not None:
            return _observation("unsupported", day)
        state = self.status(day)
        if state.state != "due" or self._claim_tenant is None:
            return state
        # The site claims its own current day and the body carries no date, so a
        # run that drifts past midnight cannot attribute the claim to this day.
        if self._current_day() != day:
            return _observation("uncertain", day)
        path = tenant_path(self.site.checkin_path, self._claim_tenant)
        response = self._request("POST", path)
        problem = _response_problem(response, day)
        if problem:
            return self._settle(problem, day)
        body = _json_object(response)
        if response.status != 200 or not isinstance(body, dict):
            return self._settle(_observation("uncertain", day), day)
        reward = reward_cents(body)
        # The POST body alone is not a receipt: the daily status must show no
        # claim left for today before this run reports success.
        confirmation = self.status(day) if self._current_day() == day else None
        if confirmation is not None and confirmation.state == "already" and self._current_day() == day:
            return _observation("success", day, reward=reward)
        return _observation("uncertain", day)

    def _settle(self, outcome: Observation, day: str) -> Observation:
        if self._current_day() != day:
            return outcome if outcome.state not in {"already", "success"} else _observation("uncertain", day)
        try:
            confirmation = self.status(day)
        except Exception:
            return outcome
        if confirmation.state == "already" and self._current_day() == day:
            return _observation("already", day)
        return outcome

    def _current_day(self) -> str:
        return datetime.now(self._zone).date().isoformat()
