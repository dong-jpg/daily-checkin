from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class SiteConfig:
    id: str
    name: str
    origin: str
    family: str = "newapi"
    login_path: str = "/login"
    user_path: str = "/api/user/self"
    checkin_path: str = "/api/user/checkin"
    status_path: str = "/api/user/checkin"
    page_path: str = "/console/personal"
    timezone: str = "Asia/Shanghai"
    timezone_verified: bool = False
    expected_uid: str | None = None
    enabled: bool = True
    login_method: str = "manual"
    login_surface: str = "dedicated"
    solver: str = "none"
    source: str = "builtin"
    version: int = 1
    #: Sub2api lottery automation: off, or which cost types a daily round may
    #: spend, in order ("bonus" = the site's gifted draws, "free" = free
    #: quota, "paid" = real balance -- only the explicit mode ever touches it).
    lottery: str = "off"


@dataclass(frozen=True)
class HttpResponse:
    status: int
    data: object
    content_type: str = "application/json"
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Identity:
    uid: str


@dataclass(frozen=True)
class Observation:
    state: str
    message: str = ""
    day: str | None = None
    reward: float | int | None = None
    reward_unit: str = "quota"
    retry_after: int | None = None


@dataclass(frozen=True)
class RunResult:
    site_id: str
    state: str
    message: str = ""
    day: str | None = None
    reward: float | int | None = None
    reward_unit: str = "quota"
    #: The day's lottery report for a sub2api site that drew; display only,
    #: the stored copy lives in the lotteries table.
    lottery: dict | None = None


@dataclass(frozen=True)
class Challenge:
    url: str
    sitekey: str
    action: str | None = None
    cdata: str | None = None


class CheckinError(Exception):
    def __init__(self, state: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.state = state
        self.message = message
        self.retry_after = retry_after


class Transport(Protocol):
    def request(self, method: str, path: str, *, json_body: dict | None = None,
                headers: dict[str, str] | None = None) -> HttpResponse: ...

    def detect_challenge(self) -> Challenge | None: ...

    def fresh_login(self, login_method: str) -> HttpResponse: ...


class PageTransport(Protocol):
    """The closed DOM channel a page-driven family uses; not every transport has it.

    Each method is one fixed action with module-level selectors and timeouts, so a
    caller can choose an action but can never supply a script or a selector.
    """

    def open_checkin_page(self) -> None: ...

    def read_site_state(self) -> dict: ...

    def click_checkin(self) -> dict: ...

    def auto_login(self) -> str: ...
