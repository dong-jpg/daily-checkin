"""Immutable, bounded data crossing browser, persistence and UI boundaries."""

from dataclasses import dataclass
import math
import re

from .config import ORIGIN

REASONS = frozenset("""
user_pause user_stop deadline daily_budget post_budget queue_empty reading_uncertain
marker_unsupported adapter_unsupported identity_unknown identity_mismatch needs_login
forbidden bad_csrf challenge rate_limited read_only server_error network_error
response_unsupported invalid_request visibility_hidden browser_closed browser_disconnected
browser_missing browser_start_failed browser_unresponsive manual_close_required
recovery_exhausted recovery_failed clock_rollback interrupted invalid_options invalid_action
busy not_running profile_locked cooldown_active summary_unavailable summary_throttled
origin_not_allowed internal_error
""".split())
RUN_STATES = frozenset("""
reading diagnosing settling resting paused stopping stopped completed interrupted uncertain
cooldown needs_user recovering
""".split())
EVIDENCE_KINDS = frozenset(
    ("observed", "acknowledged", "uncertain", "restriction", "visibility", "network_error")
)
MAX_ID = 2**63 - 1


class ReaderError(Exception):
    def __init__(self, code: str):
        self.code = code if isinstance(code, str) and code in REASONS else "internal_error"
        super().__init__(self.code)


def _integer(value, *, minimum=1, maximum=MAX_ID) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _number(value, *, minimum=0, maximum=1e15) -> bool:
    return (type(value) in (int, float) and minimum <= value <= maximum
            and math.isfinite(value))


def _require(condition: bool, code="invalid_request") -> None:
    if not condition:
        raise ReaderError(code)


def _posts(values) -> bool:
    return (isinstance(values, tuple) and len(values) <= 10000
            and all(_integer(value) for value in values))


@dataclass(frozen=True)
class Identity:
    user_id: int
    username: str
    origin: str = ORIGIN

    def __post_init__(self):
        _require(_integer(self.user_id))
        _require(isinstance(self.username, str)
                 and re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", self.username) is not None)
        _require(self.origin == ORIGIN, "origin_not_allowed")


@dataclass(frozen=True, order=True)
class PostKey:
    topic_id: int
    post_number: int

    def __post_init__(self):
        _require(_integer(self.topic_id) and _integer(self.post_number))


@dataclass(frozen=True)
class Topic:
    topic_id: int
    category_id: int
    posts_count: int

    def __post_init__(self):
        _require(all(_integer(value) for value in
                     (self.topic_id, self.category_id, self.posts_count)))


@dataclass(frozen=True)
class RunOptions:
    max_run_seconds: int = 1200
    rest_after_seconds: int = 600
    rest_seconds: int = 300
    daily_budget_seconds: int = 3600
    max_posts: int | None = None
    source: str = "latest"
    category_ids: tuple[int, ...] = ()
    dwell_seconds: float = 3.0

    def validate(self) -> None:
        valid = (
            all(_integer(value, maximum=86400) for value in (
                self.max_run_seconds, self.rest_after_seconds,
                self.rest_seconds, self.daily_budget_seconds))
            and (self.max_posts is None or _integer(self.max_posts, maximum=100000))
            and self.source in ("latest", "unread")
            and isinstance(self.category_ids, tuple) and len(self.category_ids) <= 100
            and all(_integer(value) for value in self.category_ids)
            and len(set(self.category_ids)) == len(self.category_ids)
            and _number(self.dwell_seconds, minimum=0.1, maximum=300)
        )
        _require(valid, "invalid_options")


@dataclass(frozen=True)
class Evidence:
    kind: str
    at: float
    topic_id: int | None = None
    post_numbers: tuple[int, ...] = ()
    status: int | None = None
    reason: str | None = None
    wait_seconds: float | None = None
    visibility: str | None = None
    duration_ms: float | None = None

    def __post_init__(self):
        _require(isinstance(self.kind, str) and self.kind in EVIDENCE_KINDS)
        _require(_number(self.at))
        _require(self.topic_id is None or _integer(self.topic_id))
        _require(_posts(self.post_numbers))
        _require(not self.post_numbers or self.topic_id is not None)
        _require(self.status is None or _integer(self.status, minimum=100, maximum=599))
        _require(self.reason is None or
                 (isinstance(self.reason, str) and self.reason in REASONS))
        _require(self.wait_seconds is None or _number(self.wait_seconds))
        _require(self.visibility in (None, "visible", "hidden", "unknown"))
        _require(self.duration_ms is None or _number(self.duration_ms))


@dataclass(frozen=True)
class PageSnapshot:
    topic_id: int | None
    visible_posts: tuple[int, ...]
    unread_posts: tuple[int, ...]
    marker_supported: bool
    at_bottom: bool
    stream_complete: bool
    visibility: str
    identity: Identity | None

    def __post_init__(self):
        _require(self.topic_id is None or _integer(self.topic_id))
        _require(_posts(self.visible_posts) and _posts(self.unread_posts))
        _require(all(type(value) is bool for value in
                     (self.marker_supported, self.at_bottom, self.stream_complete)))
        _require(self.visibility in ("visible", "hidden", "unknown"))
        _require(self.identity is None or isinstance(self.identity, Identity))
