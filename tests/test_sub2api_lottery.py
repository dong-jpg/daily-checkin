"""The sub2api daily lottery: pacing, cost order and fail-closed reports."""

import re
from dataclasses import replace

import pytest

from daily_checkin import sub2api_lottery
from daily_checkin.models import CheckinError, HttpResponse, SiteConfig


def envelope(data):
    return HttpResponse(200, {"code": 0, "data": data})


def status(remaining=3, bonus=1, free=True, paid=False, can_draw=True,
           enabled=True, window=True):
    return envelope({
        "enabled": enabled, "window_open": window, "can_draw": can_draw,
        "bonus_draws": bonus, "today_remaining": remaining,
        "costs": {"free": {"enabled": free, "amount": "88"},
                  "paid": {"enabled": paid, "amount": "0.10"}},
    })


def draw_response(remaining=3, can_draw=True, prize="none", amount=0.0,
                  cost_free=0.0, cost_paid=0.0):
    return envelope({"draw": {"cost_free": cost_free, "cost_paid": cost_paid,
                              "cost_activity": 0.0, "prize_type": prize,
                              "prize_amount_actual": amount},
                     "today_remaining": remaining, "can_draw": can_draw})


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, path, json_body=None):
        self.calls.append((method, path, json_body))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def site(lottery, family="sub2api"):
    return replace(SiteConfig("k40", "K40", "https://k40.example", family=family),
                   lottery=lottery)


def run_lottery(config, transport, **kwargs):
    sleeps = []
    report = sub2api_lottery.run(config, transport,
                                  sleep=sleeps.append, delay=lambda: 1.25, **kwargs)
    return report, sleeps


def test_off_mode_and_other_families_never_draw():
    for config in (site("off"), site("free", family="newapi")):
        transport = FakeTransport([])
        assert sub2api_lottery.run(config, transport) is None
        assert transport.calls == []


@pytest.mark.parametrize("answer", [
    status(enabled=False), status(window=False), status(can_draw=False),
    status(remaining=0), status(remaining="not-a-number"),
    status(remaining="1e999"), status(remaining="NaN"), status(remaining="Infinity"),
])
def test_a_closed_or_empty_lottery_reports_nothing(answer):
    transport = FakeTransport([answer])
    assert sub2api_lottery.run(site("free"), transport) is None
    assert transport.calls == [("GET", sub2api_lottery.STATUS_PATH, None)]


def test_bonus_mode_only_spends_the_gifted_rounds():
    transport = FakeTransport([status(remaining=5, bonus=2, free=True),
                               draw_response(remaining=4), draw_response(remaining=3)])
    report, sleeps = run_lottery(site("bonus"), transport)
    assert report["mode"] == "bonus" and report["draws"] == 2
    assert [call[2]["cost_type"] for call in transport.calls[1:]] == ["bonus", "bonus"]
    # A human-like pause between draws, from a fresh random value every time.
    assert sleeps == [1.25]


def test_draw_bodies_carry_unique_machine_safe_idempotency_keys():
    transport = FakeTransport([status(remaining=3, bonus=3)]
                              + [draw_response(remaining=2)] * 3)
    report, _ = run_lottery(site("bonus"), transport)
    assert report["draws"] == 3
    keys = [call[2]["idempotency_key"] for call in transport.calls[1:]]
    assert len(set(keys)) == 3
    assert all(re.fullmatch(r"[A-Za-z0-9-]{16,64}", key) for key in keys)
    assert all(call[2]["boost"] is False for call in transport.calls[1:])


def test_free_mode_spends_bonus_rounds_then_free_quota():
    transport = FakeTransport([status(remaining=4, bonus=1, free=True),
                               draw_response(remaining=3),
                               draw_response(remaining=2, prize="free", amount=30, cost_free=88),
                               draw_response(remaining=1, cost_free=88),
                               draw_response(remaining=0, can_draw=False, cost_free=88)])
    report, sleeps = run_lottery(site("free"), transport)
    assert report["draws"] == 4
    assert [call[2]["cost_type"] for call in transport.calls[1:]] == ["bonus", "free", "free", "free"]
    assert report["cost_free"] == 264.0 and report["won_free"] == 30.0
    assert sleeps == [1.25, 1.25, 1.25]


def test_free_mode_never_spends_paid_balance():
    transport = FakeTransport([status(remaining=3, bonus=0, free=True, paid=True),
                               draw_response(remaining=2), draw_response(remaining=1),
                               draw_response(remaining=0, can_draw=False)])
    report, _ = run_lottery(site("free"), transport)
    assert [call[2]["cost_type"] for call in transport.calls[1:]] == ["free"] * 3
    assert report["cost_paid"] == 0.0


def test_paid_mode_spends_paid_balance_and_free_is_the_fallback():
    transport = FakeTransport([status(remaining=3, bonus=1, free=True, paid=True),
                               draw_response(remaining=2),
                               draw_response(remaining=1, cost_paid=0.10),
                               draw_response(remaining=0, can_draw=False, cost_paid=0.10)])
    report, _ = run_lottery(site("paid"), transport)
    assert [call[2]["cost_type"] for call in transport.calls[1:]] == ["bonus", "paid", "paid"]
    assert report["cost_paid"] == 0.20
    # Free quota is the fallback only when the site has no paid option.
    transport = FakeTransport([status(remaining=2, bonus=1, free=True, paid=False),
                               draw_response(remaining=1),
                               draw_response(remaining=0, can_draw=False, cost_free=88)])
    report, _ = run_lottery(site("paid"), transport)
    assert [call[2]["cost_type"] for call in transport.calls[1:]] == ["bonus", "free"]
    assert report["cost_free"] == 88.0


def test_a_disabled_cost_type_is_skipped():
    transport = FakeTransport([status(remaining=3, bonus=2, free=False),
                               draw_response(remaining=2),
                               draw_response(remaining=1, can_draw=False)])
    report, _ = run_lottery(site("free"), transport)
    assert report["draws"] == 2
    assert [call[2]["cost_type"] for call in transport.calls[1:]] == ["bonus", "bonus"]


def test_the_sequence_stops_when_the_site_says_nothing_remains():
    transport = FakeTransport([status(remaining=5, bonus=1),
                               draw_response(remaining=4),
                               draw_response(remaining=3, can_draw=False)])
    report, _ = run_lottery(site("free"), transport)
    assert report["draws"] == 2 and report["stopped"] == "done"


def test_draws_are_capped_even_if_the_status_overpromises():
    transport = FakeTransport([status(remaining=1000, bonus=50)]
                              + [draw_response(remaining=999)] * 51)
    report, _ = run_lottery(site("bonus"), transport)
    assert report["draws"] == sub2api_lottery._MAX_DRAWS


def test_prizes_and_costs_come_only_from_the_site_responses():
    transport = FakeTransport([status(remaining=3, bonus=1, free=True),
                               draw_response(remaining=2, prize="free", amount=30),
                               draw_response(remaining=1, prize="paid", amount=0.5, cost_free=88),
                               draw_response(remaining=0, can_draw=False, cost_free=88)])
    report, _ = run_lottery(site("free"), transport)
    assert report["won_free"] == 30.0 and report["won_paid"] == 0.5
    assert report["cost_free"] == 176.0
    assert [(item["cost_type"], item["prize_type"], item["prize_amount_actual"])
            for item in report["items"]] == [("bonus", "free", 30.0),
                                              ("free", "paid", 0.5),
                                              ("free", "none", 0.0)]


def test_a_failed_draw_keeps_the_earlier_results_and_reports_the_stop():
    transport = FakeTransport([status(remaining=3, bonus=1, free=True),
                               draw_response(remaining=2),
                               CheckinError("failed", "The lottery request was not confirmed")])
    report, _ = run_lottery(site("free"), transport)
    assert report["draws"] == 1 and report["stopped"] == "error"
    assert report["error"] == "The lottery request was not confirmed"


@pytest.mark.parametrize("bad", [
    HttpResponse(500, {"code": 0, "data": {}}),
    HttpResponse(200, {"code": 401, "data": {}}),
    HttpResponse(200, {"code": 0, "data": "not-a-dict"}),
])
def test_an_unrecognized_status_answer_fails_closed_without_draws(bad):
    transport = FakeTransport([bad])
    assert sub2api_lottery.run(site("free"), transport) is None


@pytest.mark.parametrize("bad", [
    envelope({"draw": "not-a-dict", "today_remaining": 1, "can_draw": True}),
    envelope({"draw": {"cost_free": "x", "cost_paid": 0, "cost_activity": 0,
                       "prize_type": "none", "prize_amount_actual": 0},
              "today_remaining": 1, "can_draw": True}),
    envelope({"draw": {"cost_free": 0, "cost_paid": 0, "cost_activity": 0,
                       "prize_type": "mystery", "prize_amount_actual": 0},
              "today_remaining": 1, "can_draw": True}),
    envelope({"draw": {"cost_free": "1e999", "cost_paid": 0, "cost_activity": 0,
                       "prize_type": "none", "prize_amount_actual": 0},
              "today_remaining": 1, "can_draw": True}),
    envelope({"draw": {"cost_free": 0, "cost_paid": 0, "cost_activity": 0,
                       "prize_type": "free", "prize_amount_actual": "NaN"},
              "today_remaining": 1, "can_draw": True}),
])
def test_an_unrecognized_draw_answer_stops_the_sequence(bad):
    transport = FakeTransport([status(remaining=3, bonus=1, free=True),
                               draw_response(remaining=2), bad])
    report, _ = run_lottery(site("free"), transport)
    assert report["draws"] == 1 and report["stopped"] == "error"


def test_a_failure_before_any_draw_is_no_report_at_all():
    transport = FakeTransport([status(remaining=3, bonus=1, free=True),
                               RuntimeError("network-reset")])
    assert sub2api_lottery.run(site("free"), transport) is None


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "1e999", "-1e999",
                                   "Infinity", "NaN", float("inf"), float("nan")])
def test_non_finite_numbers_fail_closed_like_unreadable_ones(value):
    assert sub2api_lottery._number(value) is None
