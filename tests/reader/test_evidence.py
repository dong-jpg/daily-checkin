import json
import math

import pytest

from daily_checkin.reader.evidence import classify_response, parse_timing_request


URL = "https://linux.do/topics/timings"
FORM = "topic_id=42&topic_time=1200&timings%5B3%5D=500&timings%5B1%5D=700"


def test_timing_request_parses_actual_sorted_post_numbers_only():
    assert parse_timing_request(URL, "POST", FORM) == (42, (1, 3))


@pytest.mark.parametrize(
    "url",
    [
        URL + "?token=secret",
        URL + "#fragment",
        "http://linux.do/topics/timings",
        "https://linux.do:443/topics/timings",
        "https://linux.do:444/topics/timings",
        "https://reader:secret@linux.do/topics/timings",
        "https://evil.invalid/topics/timings",
        "https://linux.do.evil.invalid/topics/timings",
        URL + "/",
        URL + ".json",
        "https://linux.do/%74opics/timings",
        "https://linux.do/topics/../topics/timings",
        "https://linux.do/topics/timings?",
        "https://linux.do/topics/timings#",
    ],
)
def test_timing_request_rejects_origin_path_and_query_ambiguity(url):
    assert parse_timing_request(url, "POST", FORM) is None


@pytest.mark.parametrize(
    "body",
    [
        None,
        "",
        "topic_id=42",
        FORM + "&topic_id=42",
        FORM + "&topic_id=43",
        FORM + "&timings[1]=2",
        FORM + "&topic_time=2",
        FORM + "&token=secret",
        FORM.replace("topic_id=42", "topic_id=true"),
        FORM.replace("topic_id=42", "topic_id=-42"),
        FORM.replace("topic_time=1200", "topic_time=nan"),
        FORM.replace("topic_time=1200", "topic_time=inf"),
        FORM.replace("topic_time=1200", "topic_time=-1"),
        FORM.replace("=500", "=nan"),
        FORM.replace("=500", "=-5"),
        "topic_id=42&topic_time=1&timings[0]=1",
        "topic_id=42&topic_time=1&timings[01]=1",
        "topic_id=42&topic_time=1&timings[1]=1&broken=%GG",
        "topic_id=42&topic_time=1&" + "&".join(f"timings[{n}]=1" for n in range(1, 2002)),
        "x" * 65537,
    ],
)
def test_timing_request_rejects_unrecognized_or_invalid_fields(body):
    assert parse_timing_request(URL, "POST", body) is None


def test_timing_request_rejects_non_post_method():
    assert parse_timing_request(URL, "GET", FORM) is None


@pytest.mark.parametrize("content_type", [None, "text/plain", "text/html; charset=utf-8"])
def test_verified_upstream_nil_body_is_acknowledgement(content_type):
    headers = {} if content_type is None else {"Content-Type": content_type}
    event = classify_response(URL, 200, headers, "", 1000, (42, (1, 3)), 22)
    assert event.kind == "acknowledged"
    assert event.topic_id == 42
    assert event.post_numbers == (1, 3)
    assert event.duration_ms == 22


def test_html_success_is_not_read_acknowledgement():
    event = classify_response(
        URL, 200, {"content-type": "text/html"}, "<html>login</html>", 1000, (42, (1, 3))
    )
    assert event.kind == "uncertain"
    assert event.post_numbers == ()


@pytest.mark.parametrize(
    "body,headers,status,timing_request",
    [
        ('{"success":true}', {"content-type": "application/json"}, 200, (42, (1, 3))),
        ("", {"content-type": "application/json"}, 200, (42, (1, 3))),
        (" ", {}, 200, (42, (1, 3))),
        ("", {"location": "/login"}, 200, (42, (1, 3))),
        ("", {}, 204, (42, (1, 3))),
        ("", {}, 302, (42, (1, 3))),
        ("", {}, 200, None),
        ("", {}, 200, (True, (1,))),
        ("", {}, 200, (42, (1, 1))),
        ("", {}, 200, (42, ())),
    ],
)
def test_ambiguous_responses_never_acknowledge_posts(body, headers, status, timing_request):
    event = classify_response(URL, status, headers, body, 1000, timing_request)
    assert event.kind == "uncertain"
    assert event.post_numbers == ()


@pytest.mark.parametrize(
    "status,body,headers,reason",
    [
        (401, "", {}, "needs_login"),
        (403, "", {}, "forbidden"),
        (403, '{"error_type":"invalid_access","errors":["BAD CSRF"]}', {}, "bad_csrf"),
        (429, "", {}, "rate_limited"),
        (503, "", {}, "server_error"),
        (200, "", {"CF-Mitigated": "challenge"}, "challenge"),
        (
            403,
            "<html><head><title>Just a moment...</title></head></html>",
            {"content-type": "text/html"},
            "challenge",
        ),
        (503, '{"error_type":"read_only"}', {}, "read_only"),
    ],
)
def test_restrictions_are_distinct_bounded_and_never_acknowledge(status, body, headers, reason):
    event = classify_response(URL, status, headers, body, 1000, (42, (1, 3)))
    assert event.kind == "restriction"
    assert event.reason == reason
    assert event.post_numbers == ()


def test_retry_after_uses_longest_valid_seconds_or_extras_wait():
    event = classify_response(
        URL, 429, {"Retry-After": "30"}, json.dumps({"extras": {"wait_seconds": 45}}), 1000
    )
    assert event.wait_seconds == 45
    event = classify_response(
        URL,
        429,
        {"retry-after": "Thu, 01 Jan 1970 00:18:20 GMT"},
        '{"extras":{"wait_seconds":45}}',
        1000,
    )
    assert event.wait_seconds == 100


@pytest.mark.parametrize("bad", ["-1", "NaN", "Infinity", "secret", "1.5"])
def test_invalid_retry_after_is_unknown_not_zero(bad):
    event = classify_response(
        URL, 429, {"Retry-After": bad}, '{"extras":{"wait_seconds":true}}', 1000
    )
    assert event.wait_seconds is None


def test_past_retry_date_contributes_no_wait():
    event = classify_response(URL, 429, {"retry-after": "Thu, 01 Jan 1970 00:01:00 GMT"}, "", 1000)
    assert event.wait_seconds is None


@pytest.mark.parametrize(
    "url",
    [
        URL + "?token=secret",
        "https://evil.invalid/topics/timings",
        "https://linux.do/uploads/image.png",
    ],
)
def test_irrelevant_or_unsafe_response_has_no_evidence(url):
    assert classify_response(url, 429, {}, "", 1000) is None


def test_session_404_empty_is_login_required():
    event = classify_response("https://linux.do/session/current.json", 404, {}, "", 1000)
    assert event.reason == "needs_login"


def test_supported_data_success_has_no_read_acknowledgement():
    assert classify_response("https://linux.do/latest.json", 200, {}, "{}", 1000) is None


def test_unsafe_timing_measurement_is_not_retained():
    event = classify_response(URL, 200, {}, "", 1000, (42, (1,)), math.nan)
    assert event.duration_ms is None


@pytest.mark.parametrize(
    "path",
    [
        "/unread.json",
        "/t/42.json",
        "/t/topic/42/3",
        "/t/42/3",
        "/u/reader/summary.json",
        "/latest.json",
    ],
)
def test_restrictions_cover_supported_data_and_navigation_endpoints(path):
    event = classify_response("https://linux.do" + path, 429, {}, "", 1000)
    assert event.reason == "rate_limited"


@pytest.mark.parametrize("path", ["/u/../summary.json", "/u/./summary.json", "/t/x\\y/42"])
def test_normalization_sensitive_paths_are_not_supported(path):
    assert classify_response("https://linux.do" + path, 403, {}, "", 1000) is None


@pytest.mark.parametrize("value", ["1_000", "%201", "1%20", "%2B1", "1%0A"])
def test_timing_numeric_text_requires_plain_unsigned_decimal_syntax(value):
    assert parse_timing_request(URL, "POST", f"topic_id=42&topic_time=1&timings[1]={value}") is None


@pytest.mark.parametrize(
    "headers",
    [
        {"refresh": "0;url=/login"},
        {"cf-mitigated": "unrecognized"},
        {"Content-Type": "text/plain", "content-type": "text/html"},
    ],
)
def test_contradictory_or_ambiguous_metadata_never_acknowledges(headers):
    event = classify_response(URL, 200, headers, "", 1000, (42, (1,)))
    assert event.kind == "uncertain"
    assert not event.post_numbers


def test_read_only_header_is_a_restriction_for_summary():
    event = classify_response(
        "https://linux.do/u/reader/summary.json", 200, {"Discourse-Readonly": "true"}, "{}", 1000
    )
    assert event.reason == "read_only"


def test_duplicate_wait_json_cannot_inject_longer_cooldown():
    event = classify_response(
        URL, 429, {"retry-after": "20"}, '{"extras":{"wait_seconds":10,"wait_seconds":999}}', 1000
    )
    assert event.wait_seconds == 20


@pytest.mark.parametrize("status,now", [(True, 1000), (600, 1000), (200, math.nan)])
def test_invalid_response_metadata_fails_with_bounded_reason(status, now):
    from daily_checkin.reader.models import ReaderError

    with pytest.raises(ReaderError) as exc:
        classify_response(URL, status, {}, "", now, (42, (1,)))
    assert exc.value.code == "invalid_request"


@pytest.mark.parametrize(
    "marker",
    ["cf-chl-", "/cdn-cgi/challenge-platform/", "cf-browser-verification", "<title>just a moment"],
)
@pytest.mark.parametrize("content_type", ["application/json", "text/html"])
def test_user_post_json_cannot_be_mistaken_for_challenge_document(marker, content_type):
    body = json.dumps({"id": 42, "post_stream": {"posts": [{"cooked": marker}]}})
    assert (
        classify_response(
            "https://linux.do/t/42.json", 200, {"content-type": content_type}, body, 1000
        )
        is None
    )


@pytest.mark.parametrize(
    "body,content_type",
    [
        ("cf-chl-", "text/html"),
        ("<html><body><p>Discuss cf-chl- here.</p></body></html>", "text/html"),
        ("<html><head><title>Just a moment...</title></head></html>", "application/json"),
    ],
)
def test_unstructured_or_mistyped_marker_body_is_not_a_challenge(body, content_type):
    event = classify_response(URL, 200, {"content-type": content_type}, body, 1000, (42, (1,)))
    assert event.kind == "uncertain"
    assert event.reason == "response_unsupported"


@pytest.mark.parametrize(
    "body",
    [
        "<!DOCTYPE html><html><head><title>Just a moment...</title></head></html>",
        '<html><head><script src="/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1">'
        "</script></head><body></body></html>",
    ],
)
def test_structural_html_challenge_document_is_still_a_restriction(body):
    event = classify_response(
        "https://linux.do/t/42.json", 200, {"content-type": "text/html; charset=utf-8"}, body, 1000
    )
    assert event.kind == "restriction"
    assert event.reason == "challenge"


@pytest.mark.parametrize("body", [None, b"", {}, "x" * 65537])
@pytest.mark.parametrize("path,status", [("/session/current.json", 404), ("/t/42.json", 200)])
def test_unavailable_body_is_uncertain_not_empty_auth_or_ignored_success(body, path, status):
    event = classify_response("https://linux.do" + path, status, {}, body, 1000)
    assert event.kind == "uncertain"
    assert event.reason == "response_unsupported"
    assert event.post_numbers == ()


def test_oversized_challenge_document_without_header_is_uncertain_not_ignored():
    body = "<html><head><title>Just a moment...</title></head>" + "x" * 65537 + "</html>"
    event = classify_response(
        "https://linux.do/t/42.json", 200, {"content-type": "text/html"}, body, 1000
    )
    assert event.kind == "uncertain"
    assert event.reason == "response_unsupported"


@pytest.mark.parametrize(
    "status,headers,reason",
    [
        (401, {}, "needs_login"),
        (403, {}, "forbidden"),
        (429, {}, "rate_limited"),
        (503, {}, "server_error"),
        (200, {"cf-mitigated": "challenge"}, "challenge"),
        (200, {"discourse-readonly": "true"}, "read_only"),
    ],
)
def test_status_or_header_restrictions_survive_unavailable_body(status, headers, reason):
    event = classify_response(
        "https://linux.do/session/current.json",
        status,
        {**headers, "retry-after": "30"},
        None,
        1000,
    )
    assert event.kind == "restriction"
    assert event.reason == reason
    assert event.wait_seconds == 30
