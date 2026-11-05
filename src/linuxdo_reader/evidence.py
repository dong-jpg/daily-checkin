"""Passive response classification; this module cannot generate site requests."""

from email.utils import parsedate_to_datetime
import json
import math
import re
from urllib.parse import parse_qsl, urlsplit

from .models import ORIGIN, Evidence, ReaderError

_MAX_BODY = 65536
_MAX_POSTS = 2000
_MAX_ID = 2**63 - 1
_TIMING_PATH = "/topics/timings"
_SESSION_PATH = "/session/current.json"
_USERNAME = r"[A-Za-z0-9_.-]{1,60}"
_SUPPORTED_PATH = re.compile(
    rf"(?:/topics/timings|/session/current\.json|/(?:latest|unread)\.json|"
    rf"/c/(?:[^/%?#]+/)?[1-9][0-9]*\.json|"
    rf"/t/(?:[^/%?#]+/)?[1-9][0-9]*(?:\.json|/[1-9][0-9]*)?|"
    rf"/u/{_USERNAME}/summary\.json|/login|/)"
)


def _number(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1e15 and math.isfinite(value)


def _positive_id(value: object) -> bool:
    return type(value) is int and 0 < value <= _MAX_ID


def _path(url: object) -> str | None:
    if not isinstance(url, str) or len(url) > 4096 or "?" in url or "#" in url:
        return None
    if any(ord(char) <= 32 or ord(char) == 127 for char in url):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    # Exact authority also rules out credentials, noncanonical ports, and lookalike hosts.
    if parsed.scheme != "https" or parsed.netloc != ORIGIN.removeprefix("https://"):
        return None
    if "\\" in parsed.path or any(part in (".", "..") for part in parsed.path.split("/")):
        return None
    return parsed.path if _SUPPORTED_PATH.fullmatch(parsed.path) else None


def _form_number(value: str) -> bool:
    if len(value) > 100 or re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", value) is None:
        return False
    try:
        parsed = float(value)
    except ValueError:
        return False
    return math.isfinite(parsed) and parsed >= 0


def parse_timing_request(
    url: str, method: str, body: str | None
) -> tuple[int, tuple[int, ...]] | None:
    if _path(url) != _TIMING_PATH or method != "POST":
        return None
    if not isinstance(body, str) or not body or len(body) > _MAX_BODY:
        return None
    if re.search(r"%(?![0-9A-Fa-f]{2})", body):
        return None
    try:
        fields = parse_qsl(
            body,
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=_MAX_POSTS + 2,
            encoding="utf-8",
            errors="strict",
        )
    except (ValueError, UnicodeError):
        return None
    values = {}
    posts = []
    for key, value in fields:
        if key in values:
            return None
        values[key] = value
        if key == "topic_id":
            if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) > _MAX_ID:
                return None
        elif key == "topic_time":
            if not _form_number(value):
                return None
        else:
            match = re.fullmatch(r"timings\[([1-9][0-9]{0,18})\]", key)
            if match is None or not _form_number(value):
                return None
            number = int(match[1])
            if number > _MAX_ID:
                return None
            posts.append(number)
    if "topic_id" not in values or "topic_time" not in values or not posts:
        return None
    return int(values["topic_id"]), tuple(sorted(posts))


def _request_valid(request: object) -> bool:
    return (
        isinstance(request, tuple)
        and len(request) == 2
        and _positive_id(request[0])
        and isinstance(request[1], tuple)
        and 0 < len(request[1]) <= _MAX_POSTS
        and all(_positive_id(value) for value in request[1])
        and tuple(sorted(set(request[1]))) == request[1]
    )


def _headers(headers: object) -> dict | None:
    if not isinstance(headers, dict) or len(headers) > 128:
        return None
    result = {}
    for key, value in headers.items():
        if not isinstance(key, str) or not isinstance(value, str):
            return None
        if len(key) > 256 or len(value) > 8192 or key.lower() in result:
            return None
        result[key.lower()] = value.strip()
    return result


def _unique_object(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _json_body(body: str) -> dict:
    if len(body) > _MAX_BODY:
        return {}
    try:
        data = json.loads(body, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _wait(headers: dict, payload: dict, now: float) -> float | None:
    waits = []
    retry = headers.get("retry-after", "")
    if re.fullmatch(r"[0-9]{1,15}", retry):
        waits.append(float(retry))
    elif retry:
        try:
            date = parsedate_to_datetime(retry)
            if date.tzinfo is not None:
                seconds = date.timestamp() - now
                if _number(seconds):
                    waits.append(seconds)
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    extras = payload.get("extras")
    if isinstance(extras, dict) and _number(extras.get("wait_seconds")):
        waits.append(extras["wait_seconds"])
    return max(waits) if waits else None


def _html_challenge(headers: dict, body: str | None) -> bool:
    content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if body is None or content_type != "text/html":
        return False
    # A post can discuss challenge markers; only the document head is authoritative here.
    document = re.match(
        r"\s*(?:<!doctype\s+html\b[^>]*>\s*)?<html\b[^>]*>\s*<head\b[^>]*>(.*?)</head\s*>",
        body,
        re.IGNORECASE | re.DOTALL,
    )
    if document is None:
        return False
    head = document[1]
    return bool(
        re.search(r"<title\b[^>]*>\s*just a moment(?:\.{3})?\s*</title\s*>", head, re.IGNORECASE)
        or re.search(
            r"<script\b[^>]*\bsrc\s*=\s*(['\"])(?:https://linux\.do)?"
            r"/cdn-cgi/challenge-platform/[^'\"]*\1",
            head,
            re.IGNORECASE,
        )
    )


def _restriction(
    path: str, status: int, headers: dict, body: str | None, payload: dict
) -> str | None:
    lowered = body.lower() if body is not None else ""
    error_type = payload.get("error_type")
    if headers.get("cf-mitigated", "").lower() == "challenge" or _html_challenge(headers, body):
        return "challenge"
    if headers.get("discourse-readonly", "").lower() == "true" or error_type == "read_only":
        return "read_only"
    if status == 429:
        return "rate_limited"
    if status == 401 or (path == _SESSION_PATH and status == 404 and body == ""):
        return "needs_login"
    if status == 403:
        if "csrf" in lowered:
            return "bad_csrf"
        return "forbidden"
    if status >= 500:
        return "server_error"
    return None


def classify_response(
    url: str,
    status: int,
    headers: dict,
    body: str,
    now: float,
    request: tuple[int, tuple[int, ...]] | None = None,
    duration_ms: float | None = None,
) -> Evidence | None:
    path = _path(url)
    if path is None:
        return None
    if type(status) is not int or not 100 <= status <= 599 or not _number(now):
        raise ReaderError("invalid_request")
    clean_headers = _headers(headers)
    valid_body = isinstance(body, str) and len(body) <= _MAX_BODY
    safe_body = body if valid_body else None
    payload = _json_body(safe_body) if safe_body is not None else {}
    valid_request = _request_valid(request)
    topic_id = request[0] if valid_request and path == _TIMING_PATH else None
    details = {
        "at": now,
        "topic_id": topic_id,
        "status": status,
        "duration_ms": duration_ms if _number(duration_ms) else None,
    }
    reason = _restriction(path, status, clean_headers or {}, safe_body, payload)
    if reason:
        return Evidence(
            "restriction",
            reason=reason,
            wait_seconds=_wait(clean_headers or {}, payload, now),
            **details,
        )
    if path != _TIMING_PATH and status == 200 and valid_body:
        return None
    content_type = (clean_headers or {}).get("content-type", "").split(";", 1)[0].strip().lower()
    if (
        path == _TIMING_PATH
        and valid_request
        and status == 200
        and valid_body
        and body == ""
        and clean_headers is not None
        and not any(key in clean_headers for key in ("location", "refresh", "cf-mitigated"))
        and content_type in ("", "text/plain", "text/html")
    ):
        return Evidence("acknowledged", post_numbers=request[1], **details)
    return Evidence("uncertain", reason="response_unsupported", **details)
