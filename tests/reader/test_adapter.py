import math

import pytest

from daily_checkin.reader.adapter import (
    parse_identity,
    parse_summary,
    parse_topic,
    parse_topics,
    summary_delta,
)
from daily_checkin.reader.models import Identity, ReaderError, Topic


def test_session_current_identity_uses_current_user_only():
    assert parse_identity({"current_user": {"id": 7, "username": "reader"}}) == Identity(
        7, "reader"
    )


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"user": {"id": 7, "username": "reader"}},
        {"current_user": {"id": True, "username": "reader"}},
        {"current_user": {"id": 0, "username": "reader"}},
        {"current_user": {"id": 7, "username": "x/?secret"}},
    ],
)
def test_identity_unknown_is_bounded(payload):
    with pytest.raises(ReaderError) as exc:
        parse_identity(payload)
    assert exc.value.code == "identity_unknown"


def test_topics_use_supported_list_shape_and_filter_categories():
    payload = {
        "topic_list": {
            "topics": [
                {"id": 42, "category_id": 4, "posts_count": 3, "title": "ignored"},
                {"id": 43, "category_id": 5, "posts_count": 8},
            ]
        }
    }
    assert parse_topics(payload) == [Topic(42, 4, 3), Topic(43, 5, 8)]
    assert parse_topics(payload, (5,)) == [Topic(43, 5, 8)]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"topics": []},
        {"topic_list": {"topics": "no"}},
        {"topic_list": {"topics": [{"id": True, "category_id": 4, "posts_count": 3}]}},
        {"topic_list": {"topics": [{"id": 42, "category_id": 4, "posts_count": -1}]}},
        {"topic_list": {"topics": [{"id": 42, "category_id": 4, "posts_count": 1}] * 2}},
    ],
)
def test_topics_reject_malformed_or_duplicate_records(payload):
    with pytest.raises(ReaderError):
        parse_topics(payload)


def topic_payload():
    return {
        "id": 42,
        "highest_post_number": 999,
        "post_stream": {
            "stream": [100, 103],
            "posts": [{"id": 100, "post_number": 1}, {"id": 103, "post_number": 4}],
        },
    }


def test_topic_uses_actual_numbers_and_stream_ids_not_highest_number():
    assert parse_topic(topic_payload()) == {
        "topic_id": 42,
        "post_numbers": (1, 4),
        "stream_ids": (100, 103),
        "stream_complete": True,
    }


def test_partial_loaded_stream_is_incomplete():
    payload = topic_payload()
    payload["post_stream"]["stream"].append(107)
    assert parse_topic(payload)["stream_complete"] is False


@pytest.mark.parametrize("modifier", ["gaps", "filter", "mega", "no_stream"])
def test_omission_indicators_prevent_completion(modifier):
    payload = topic_payload()
    if modifier == "gaps":
        payload["post_stream"]["gaps"] = {"before": [98]}
    elif modifier == "filter":
        payload["post_stream"]["filter"] = "summary"
    elif modifier == "mega":
        payload["isMegaTopic"] = True
    else:
        del payload["post_stream"]["stream"]
    assert parse_topic(payload)["stream_complete"] is False


@pytest.mark.parametrize("change", ["duplicate_id", "duplicate_number", "wrong_topic"])
def test_topic_rejects_ambiguous_loaded_posts(change):
    payload = topic_payload()
    post = payload["post_stream"]["posts"][1]
    field = {"duplicate_id": "id", "duplicate_number": "post_number", "wrong_topic": "topic_id"}
    post[field[change]] = {
        "duplicate_id": 100,
        "duplicate_number": 1,
        "wrong_topic": 43,
    }[change]
    with pytest.raises(ReaderError):
        parse_topic(payload)


def test_summary_is_account_scoped_allowlisted_and_zero_is_valid():
    result = parse_summary(
        {
            "user_summary": {
                "posts_read_count": 0,
                "topics_entered": 8,
                "time_read": 2.5,
                "likes_given": 77,
                "email": "secret",
            }
        },
        Identity(7, "reader"),
        1000,
    )
    assert result == {
        "user_id": 7,
        "origin": "https://linux.do",
        "fetched_at": 1000,
        "window": "lifetime",
        "metrics": {"posts_read_count": 0, "topics_entered": 8, "time_read": 2.5},
    }


@pytest.mark.parametrize("bad", [True, -1, math.nan, math.inf, "7", None])
def test_invalid_summary_metrics_are_absent_not_zero(bad):
    result = parse_summary({"user_summary": {"posts_read_count": bad}}, Identity(7, "reader"), 1000)
    assert result["metrics"] == {}


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"user_summary": None},
        {"user_summary": {}, "user": {"id": 8, "username": "other"}},
        {"user_summary": {"user_id": 8}},
    ],
)
def test_summary_requires_supported_shape_and_no_identity_contradiction(payload):
    with pytest.raises(ReaderError):
        parse_summary(payload, Identity(7, "reader"), 1000)


def summary(at=1000, count=10):
    return parse_summary({"user_summary": {"posts_read_count": count}}, Identity(7, "reader"), at)


def test_delta_is_account_level_and_requires_a_shared_metric():
    assert summary_delta(summary(), summary(1100, 13)) == {
        "user_id": 7,
        "origin": "https://linux.do",
        "window": "lifetime",
        "from_at": 1000,
        "to_at": 1100,
        "metrics": {"posts_read_count": 3},
        "attribution": "account",
    }
    assert summary_delta(None, summary()) is None
    assert summary_delta(summary(), {**summary(1100), "metrics": {}}) is None


@pytest.mark.parametrize(
    "patch",
    [
        {"user_id": 8},
        {"origin": "https://evil.invalid"},
        {"window": "weekly"},
        {"fetched_at": 999},
        {"fetched_at": math.nan},
        {"metrics": {"posts_read_count": 9}},
        {"metrics": {"posts_read_count": True}},
    ],
)
def test_delta_rejects_identity_window_time_or_metric_regression(patch):
    assert summary_delta(summary(), {**summary(1100, 13), **patch}) is None
