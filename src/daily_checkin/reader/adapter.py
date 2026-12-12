"""Pure, allowlisted parsers for the supported Discourse JSON contracts."""

import math
import re

from .models import ORIGIN, Identity, ReaderError, Topic

_MAX_ID = 2**63 - 1
_MAX_ITEMS = 10000
_METRICS = ("posts_read_count", "topics_entered", "time_read")


def _positive_id(value: object) -> bool:
    return type(value) is int and 0 < value <= _MAX_ID


def _number(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1e15 and math.isfinite(value)


def _mapping(value: object, code: str = "adapter_unsupported") -> dict:
    if not isinstance(value, dict) or len(value) > _MAX_ITEMS:
        raise ReaderError(code)
    return value


def _sequence(value: object) -> list:
    if not isinstance(value, list) or len(value) > _MAX_ITEMS:
        raise ReaderError("adapter_unsupported")
    return value


def parse_identity(payload: object) -> Identity:
    """Only /session/current.json's current_user establishes identity."""
    data = _mapping(payload, "identity_unknown")
    user = _mapping(data.get("current_user"), "identity_unknown")
    username = user.get("username")
    if not _positive_id(user.get("id")) or not isinstance(username, str):
        raise ReaderError("identity_unknown")
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", username) is None:
        raise ReaderError("identity_unknown")
    return Identity(user["id"], username)


def parse_topics(payload: object, category_ids: tuple[int, ...] = ()) -> list[Topic]:
    if (
        not isinstance(category_ids, tuple)
        or len(category_ids) > 100
        or not all(_positive_id(value) for value in category_ids)
        or len(set(category_ids)) != len(category_ids)
    ):
        raise ReaderError("invalid_request")
    data = _mapping(payload)
    topics = _sequence(_mapping(data.get("topic_list")).get("topics"))
    result = []
    seen = set()
    for item in topics:
        item = _mapping(item)
        values = [item.get(key) for key in ("id", "category_id", "posts_count")]
        if not all(_positive_id(value) for value in values) or values[0] in seen:
            raise ReaderError("adapter_unsupported")
        seen.add(values[0])
        if not category_ids or values[1] in category_ids:
            result.append(Topic(*values))
    return result


def parse_topic(payload: object) -> dict:
    data = _mapping(payload)
    topic_id = data.get("id")
    if not _positive_id(topic_id):
        raise ReaderError("adapter_unsupported")
    stream = _mapping(data.get("post_stream"))
    posts = _sequence(stream.get("posts"))
    stream_ids = _sequence(stream["stream"]) if "stream" in stream else []
    if not all(_positive_id(value) for value in stream_ids):
        raise ReaderError("adapter_unsupported")
    if len(set(stream_ids)) != len(stream_ids):
        raise ReaderError("adapter_unsupported")
    post_ids = set()
    post_numbers = set()
    for post in posts:
        post = _mapping(post)
        post_id, number = post.get("id"), post.get("post_number")
        if (
            not _positive_id(post_id)
            or not _positive_id(number)
            or post_id in post_ids
            or number in post_numbers
            or (
                "topic_id" in post
                and (not _positive_id(post["topic_id"]) or post["topic_id"] != topic_id)
            )
        ):
            raise ReaderError("adapter_unsupported")
        post_ids.add(post_id)
        post_numbers.add(number)
    # Equal loaded IDs only prove local completeness when no omitted scope is indicated.
    omitted = any(
        scope.get(key)
        for scope in (data, stream)
        for key in ("gaps", "filter", "filters", "user_filters", "isMegaTopic", "is_mega_topic")
    )
    return {
        "topic_id": topic_id,
        "post_numbers": tuple(sorted(post_numbers)),
        "stream_ids": tuple(stream_ids),
        "stream_complete": bool(stream_ids) and not omitted and post_ids == set(stream_ids),
    }


def parse_summary(payload: object, identity: Identity, now: float) -> dict:
    """The caller must freshly verify identity before fetching a potentially cached summary."""
    if not isinstance(identity, Identity) or identity.origin != ORIGIN:
        raise ReaderError("identity_unknown")
    if not _number(now):
        raise ReaderError("invalid_request")
    data = _mapping(payload, "summary_unavailable")
    summary = _mapping(data.get("user_summary"), "summary_unavailable")
    bindings = [(summary, "user_id")]
    if "user" in data:
        bindings.append((_mapping(data["user"], "identity_mismatch"), "id"))
    for binding, id_key in bindings:
        if id_key in binding and (
            not _positive_id(binding[id_key]) or binding[id_key] != identity.user_id
        ):
            raise ReaderError("identity_mismatch")
        if "username" in binding and binding["username"] != identity.username:
            raise ReaderError("identity_mismatch")
    return {
        "user_id": identity.user_id,
        "origin": identity.origin,
        "fetched_at": now,
        "window": "lifetime",
        "metrics": {key: summary[key] for key in _METRICS if _number(summary.get(key))},
    }


def _valid_summary(value: object) -> bool:
    if not isinstance(value, dict) or len(value) > _MAX_ITEMS:
        return False
    metrics = value.get("metrics")
    return (
        _positive_id(value.get("user_id"))
        and value.get("origin") == ORIGIN
        and value.get("window") == "lifetime"
        and _number(value.get("fetched_at"))
        and isinstance(metrics, dict)
        and len(metrics) <= len(_METRICS)
        and all(key in _METRICS and _number(number) for key, number in metrics.items())
    )


def summary_delta(before: dict | None, after: dict | None) -> dict | None:
    if not _valid_summary(before) or not _valid_summary(after):
        return None
    if any(before[key] != after[key] for key in ("user_id", "origin", "window")):
        return None
    if after["fetched_at"] < before["fetched_at"]:
        return None
    common = before["metrics"].keys() & after["metrics"].keys()
    if not common or any(after["metrics"][key] < before["metrics"][key] for key in common):
        return None
    return {
        "user_id": after["user_id"],
        "origin": after["origin"],
        "window": after["window"],
        "from_at": before["fetched_at"],
        "to_at": after["fetched_at"],
        "metrics": {key: after["metrics"][key] - before["metrics"][key] for key in sorted(common)},
        "attribution": "account",
    }
