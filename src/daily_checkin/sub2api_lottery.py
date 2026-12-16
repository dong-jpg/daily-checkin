"""Sub2api lottery draws, paced like a person and reported as a receipt.

The family's SPA exposes GET /api/v1/lottery/status and POST /api/v1/lottery
(one draw per request, with a caller-chosen idempotency key). This module turns
a confirmed check-in into a bounded sequence of draws: the site's own status
decides what is available, every draw waits a fresh random pause so the timing
never looks automated, and the report only aggregates numbers the site itself
returned -- no invented prizes, no balance math of our own.
"""

import math
import random
import secrets
import time

from .models import CheckinError, HttpResponse

STATUS_PATH = "/api/v1/lottery/status"
DRAW_PATH = "/api/v1/lottery"
#: The human-like pause between two draws: a fresh random value every time.
_DELAY_WINDOW = (2.0, 6.0)
#: A hard ceiling so a misread status answer can never loop draws forever.
_MAX_DRAWS = 50

#: Which cost types each lottery mode may spend, in order. "bonus" draws are
#: gifted by the site and cost nothing; "free" spends free quota; "paid"
#: spends real balance -- only the explicit "paid" mode ever touches it.
_COST_ORDER = {
    "bonus": ("bonus",),
    "free": ("bonus", "free"),
    "paid": ("bonus", "paid", "free"),
}
_PRIZE_TYPES = {"none", "free", "paid", "activity"}
_COST_TYPES = {"bonus", "free", "paid", "activity"}
_DRAW_FIELDS = ("cost_free", "cost_paid", "cost_activity")


def _number(value: object) -> float | None:
    # Non-finite answers ("1e999", "NaN", inf) fail closed like unreadable
    # ones: they must never reach the report or the stored receipt JSON.
    if type(value) in (int, float) and not isinstance(value, bool):
        parsed = float(value)
    elif isinstance(value, str):
        try:
            parsed = float(value)
        except ValueError:
            return None
    else:
        return None
    return parsed if math.isfinite(parsed) else None


def _envelope(response: HttpResponse) -> dict:
    """The site's own {code: 0, data} envelope, or a fixed safe error."""
    if not isinstance(response, HttpResponse) or response.status != 200:
        raise CheckinError("failed", "The lottery request was not confirmed")
    body = response.data
    if (not isinstance(body, dict) or body.get("code") != 0
            or not isinstance(body.get("data"), dict)):
        raise CheckinError("failed", "The lottery response was not recognized")
    return body["data"]


def _draw_body(cost_type: str) -> dict:
    return {"cost_type": cost_type, "idempotency_key": secrets.token_hex(16),
            "boost": False}


def _accumulate(report: dict, draw: dict, cost: str) -> None:
    for field in _DRAW_FIELDS:
        value = _number(draw.get(field))
        if value is None:
            raise CheckinError("failed", "The lottery response was not recognized")
        report[field] += value
    kind = draw.get("prize_type")
    prize = _number(draw.get("prize_amount_actual"))
    if kind not in _PRIZE_TYPES or prize is None:
        raise CheckinError("failed", "The lottery response was not recognized")
    if kind != "none":
        report["won_" + kind] += prize
    report["items"].append({"cost_type": cost, "prize_type": kind,
                            "prize_amount_actual": prize})


def run(site, transport, *, day: str | None = None, sleep=time.sleep,
        delay=None) -> dict | None:
    """Draw the day's lottery for one sub2api site; None when nothing was drawn.

    Failures never propagate: a refusal before any confirmed draw yields None,
    and a later refused or unreadable draw stops the sequence and is reported
    in the report, so a check-in verdict can never become a lottery error.
    """
    if site.family != "sub2api" or site.lottery not in _COST_ORDER:
        return None
    pause = delay if callable(delay) else (lambda: random.uniform(*_DELAY_WINDOW))
    report = {"day": day, "mode": site.lottery, "draws": 0, "items": [],
              "cost_free": 0.0, "cost_paid": 0.0, "cost_activity": 0.0,
              "won_free": 0.0, "won_paid": 0.0, "won_activity": 0.0,
              "stopped": "done", "error": None}
    try:
        status = _envelope(transport.request("GET", STATUS_PATH))
        if (status.get("enabled") is not True or status.get("window_open") is not True
                or status.get("can_draw") is not True):
            return None
        remaining = _number(status.get("today_remaining"))
        if remaining is None or remaining <= 0:
            return None
        budget = int(min(remaining, _MAX_DRAWS))
        bonus_left = _number(status.get("bonus_draws")) or 0.0
        costs = status.get("costs") if isinstance(status.get("costs"), dict) else {}
        for cost in _COST_ORDER[site.lottery]:
            while report["draws"] < budget:
                if cost == "bonus" and bonus_left <= 0:
                    break
                if cost != "bonus":
                    entry = costs.get(cost)
                    if not isinstance(entry, dict) or entry.get("enabled") is not True:
                        break
                if report["draws"]:
                    sleep(pause())
                data = _envelope(transport.request("POST", DRAW_PATH, json_body=_draw_body(cost)))
                draw = data.get("draw")
                if not isinstance(draw, dict):
                    raise CheckinError("failed", "The lottery response was not recognized")
                _accumulate(report, draw, cost)
                report["draws"] += 1
                if cost == "bonus":
                    bonus_left -= 1
                # today_remaining after a draw already excludes it, so the
                # remaining allowance is draws_so_far + what the site reports left.
                left = _number(data.get("today_remaining"))
                if data.get("can_draw") is False or (left is not None and left <= 0):
                    return report
                if left is not None:
                    budget = int(min(report["draws"] + left, _MAX_DRAWS))
        return report
    except CheckinError as error:
        if not report["draws"]:
            return None
        report["stopped"], report["error"] = "error", error.message
        return report
    except Exception:
        if not report["draws"]:
            return None
        report["stopped"], report["error"] = "error", "The lottery sequence was interrupted"
        return report
