"""Result digests and one optional outbound webhook.

The reference Qinglong script pushes through the panel's notify(); this
project has no panel, so a digest is POSTed to a URL the operator owns.
The POST is fire-and-forget: a failed notification is reported on stderr
and never changes the run result or its exit code.
"""

import json
import os

import httpx

WEBHOOK_ENV = "DAILY_CHECKIN_NOTIFY_WEBHOOK"
HEADERS_ENV = "DAILY_CHECKIN_NOTIFY_HEADERS"
TIMEOUT = 10.0
CALM_STATES = {"success", "already", "ready", "skipped"}


def configured_webhook() -> str | None:
    """The operator-owned digest URL, or None when no digest is wanted."""
    value = os.environ.get(WEBHOOK_ENV, "").strip()
    return value or None


def _extra_headers() -> dict[str, str]:
    raw = os.environ.get(HEADERS_ENV, "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(key): str(value) for key, value in parsed.items()
            if isinstance(value, (str, int, float))}


def digest(results, renewal=None) -> tuple[str, str]:
    """One line of headline and a short body; site secrets never appear."""
    calm = sum(1 for result in results if result.get("state") in CALM_STATES)
    attention = [result for result in results if result.get("state") not in CALM_STATES]
    day = next((result.get("day") for result in results if result.get("day")), "")
    title = "daily-checkin %s: %d ok, %d need attention" % (day, calm, len(attention))
    lines = ["%s: %s" % (result.get("site_id"), result.get("state"))
             for result in attention]
    if renewal:
        points = renewal.get("points")
        lines.append("points %s, renewed %s, errors %s" % (
            points, renewal.get("executed"), renewal.get("errors")))
        for entry in renewal.get("renewals", ()):
            if entry.get("action") != "skipped":
                lines.append("renew %s %s: %s" % (entry.get("product_type"),
                                                    entry.get("instance_id"),
                                                    entry.get("reason")))
        if renewal.get("error"):
            lines.append("renewal: %s" % renewal["error"])
    return title, "\n".join(lines)


def send(url: str, title: str, body: str) -> bool:
    """POST the digest as JSON; a refused or failed POST is reported, not raised."""
    try:
        response = httpx.post(url, json={"title": title, "body": body},
                              headers=_extra_headers(), timeout=TIMEOUT)
    except httpx.HTTPError:
        return False
    return 200 <= response.status_code < 300
