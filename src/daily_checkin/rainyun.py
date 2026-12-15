"""Rainyun (雨云) check-in as a controlled DOM channel.

The site exposes no check-in API: the reference implementation
(LMTXQ/Rainyun-QingLong, MIT) clicks a button and reads a badge. This family
therefore drives a fixed set of page actions whose selectors are module
constants -- they are never accepted from configuration, the UI or a site record.
"""

from datetime import date

from .models import CheckinError, Identity, Observation, SiteConfig

# Selectors and markers, as observed by the reference implementation. The page
# scripts take them as arguments, so a retuned selector has exactly one home.
BUTTON_SELECTOR = "button.daily-check-in-task"
BADGE_SELECTOR = "button.daily-check-in-task .badge"
#: The SPA shell mounts into #app; until it has children the app has not booted.
APP_SELECTOR = "#app"
BADGE_UNSIGNED = "去签到"
BADGE_SIGNED_MARK = "已完成"
TITLE_SELECTOR = ".daily-check-in__title"
SIGNED_TITLE_MARK = "今日已签到"
STATUS_SELECTOR = ".daily-check-in__status"
SIGNED_STATUS_MARK = "已领取"
REWARD_SELECTOR = "button.daily-check-in__reward"
REWARD_LABEL = "500 积分"
CAP_WIDGET = "cap-widget"
TCAPTCHA_FRAME = "tcaptcha_iframe_dy"

#: The login form posts its credentials to the API origin, not to the page origin.
API_ORIGIN = "https://api.v2.rainyun.com"
LOGIN_POST_PATH = "/user/login"
#: The check-in's proof of work is fetched from this third-party origin.
CAP_ORIGIN = "https://cap.rainyun.cn"

#: The reward the tool claims for itself; the site offers this option in the modal.
REWARD_POINTS = 500
REWARD_UNIT = "points"

_MESSAGES = {
    "due": "No check-in receipt was found for this day.",
    "already": "The site confirmed a check-in for this day.",
    "success": "The site confirmed the check-in.",
    "needs_login": "The site requires a verified login.",
    "needs_verification": "The site demands a human verification step that this tool will not bypass.",
    "uncertain": "The site response could not establish a check-in receipt.",
    "unsupported": "This site operation is not supported or is disabled.",
}


def _validate_day(day: str) -> None:
    try:
        if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
            raise ValueError
    except (ValueError, TypeError):
        raise CheckinError("uncertain", _MESSAGES["uncertain"]) from None


def state_from_page(raw: object) -> dict:
    """Interpret one page snapshot; any malformed field means "unreadable"."""
    if not isinstance(raw, dict):
        return {"authenticated": False, "signed": None, "badge": None, "title": None, "status": None}
    fields = {}
    for key in ("badge", "title", "status"):
        value = raw.get(key)
        if value is not None and (not isinstance(value, str) or len(value) > 200):
            return {"authenticated": False, "signed": None, "badge": None, "title": None, "status": None}
        fields[key] = value.strip() if isinstance(value, str) else None
    badge, title, status = fields["badge"], fields["title"], fields["status"]
    # The button only exists on the signed-in earn page.
    authenticated = badge is not None or title is not None or status is not None
    signed = None
    if authenticated:
        signed = bool(
            (badge is not None and BADGE_SIGNED_MARK in badge)
            or SIGNED_TITLE_MARK in (title or "")
            or SIGNED_STATUS_MARK in (status or "")
        )
    return {"authenticated": authenticated, "signed": signed, **fields}


class RainyunAdapter:
    """Identity comes from the Rainyun API key; the check-in is a page action."""

    def __init__(self, site: SiteConfig, transport):
        self.site = site
        self.transport = transport

    def _observation(self, state: str, day: str, *, reward=None) -> Observation:
        return Observation(state, _MESSAGES[state], day, reward, REWARD_UNIT)

    def _read_state(self) -> dict:
        try:
            state = state_from_page(self.transport.read_site_state())
        except CheckinError:
            raise
        except Exception:
            raise CheckinError("failed", "The site state could not be read") from None
        if state["authenticated"]:
            return state
        # An expired session is the normal case after the cloud PC has been off.
        # One attempt per browser session is allowed, never a retry loop.
        if self.site.login_method == "rainyun-auto":
            try:
                # A live session can sit on a page that shows none of the earn
                # page's state: the login page redirects to the dashboard when
                # the browser is already signed in. The earn page is opened
                # before the session is judged expired.
                self.transport.open_checkin_page()
                state = state_from_page(self.transport.read_site_state())
                if state["authenticated"]:
                    return state
                if self.transport.auto_login() == "logged_in":
                    self.transport.open_checkin_page()
                    state = state_from_page(self.transport.read_site_state())
                    if state["authenticated"]:
                        return state
            except Exception:
                pass
        raise CheckinError("needs_login", _MESSAGES["needs_login"])

    def _points(self) -> int | None:
        from .rainyun_points import RainyunClient, RainyunError, api_key

        key = api_key()
        if not key:
            return None
        try:
            return RainyunClient(key).points()
        except RainyunError:
            return None

    def identity(self) -> Identity:
        from .rainyun_points import RainyunError, account_id

        # The browser session proves the login; the API key proves the account.
        self._read_state()
        try:
            uid = account_id()
        except RainyunError:
            raise CheckinError("needs_login", "A Rainyun API key is required to bind this account") from None
        if self.site.expected_uid is not None and uid != str(self.site.expected_uid):
            raise CheckinError("identity_mismatch", "The signed-in account does not match the bound identity")
        return Identity(uid)

    def status(self, day: str) -> Observation:
        _validate_day(day)
        if not self.site.enabled:
            return self._observation("unsupported", day)
        state = self._read_state()
        return self._observation("already" if state["signed"] else "due", day)

    def submit(self, day: str, *, token: str | None = None) -> Observation:
        _validate_day(day)
        if not self.site.enabled:
            return self._observation("unsupported", day)
        if token is not None:
            return self._observation("unsupported", day)
        state = self._read_state()
        if state["signed"]:
            return self._observation("already", day)
        balance = self._points()
        try:
            outcome = self.transport.click_checkin()
        except CheckinError as error:
            state = error.state if error.state in _MESSAGES else "uncertain"
            if state == "needs_verification":
                # A refused verification can still follow a real claim, so the
                # point balance is read before a person is asked to step in.
                claimed = self._points()
                if balance is not None and claimed is not None and claimed > balance:
                    return self._observation("success", day, reward=claimed - balance)
                return self._observation("needs_verification", day)
            raise CheckinError(state, _MESSAGES[state]) from None
        except Exception:
            raise CheckinError("uncertain", _MESSAGES["uncertain"]) from None
        if not isinstance(outcome, dict):
            return self._observation("uncertain", day)
        if outcome.get("signed") is True:
            return self._observation("success", day, reward=REWARD_POINTS)
        # The badge stays on 去签到 after a claim, so the point balance is the
        # only receipt this site gives: a rise confirms the check-in.
        claimed = self._points()
        if balance is not None and claimed is not None and claimed > balance:
            return self._observation("success", day, reward=claimed - balance)
        return self._observation("uncertain", day)
