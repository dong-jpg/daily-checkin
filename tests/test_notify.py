import httpx

from daily_checkin.notify import configured_webhook, digest, send


def test_webhook_env_must_be_non_blank(monkeypatch):
    monkeypatch.setenv("DAILY_CHECKIN_NOTIFY_WEBHOOK", " https://example.test/hook ")
    assert configured_webhook() == "https://example.test/hook"
    monkeypatch.setenv("DAILY_CHECKIN_NOTIFY_WEBHOOK", "   ")
    assert configured_webhook() is None


def test_digest_counts_calm_results_and_lists_attention():
    results = [
        {"site_id": "alpha", "state": "success", "day": "2026-12-14"},
        {"site_id": "beta", "state": "already", "day": "2026-12-14"},
        {"site_id": "gamma", "state": "needs_login", "day": "2026-12-14"},
    ]
    title, body = digest(results)
    assert "2026-12-14" in title and "2 ok, 1 need attention" in title
    assert "gamma: needs_login" in body
    assert "alpha" not in body and "beta" not in body


def test_digest_lists_only_acted_renewals():
    renewal = {"points": 6500, "executed": 1, "errors": 0, "renewals": [
        {"product_type": "rgs", "instance_id": 81359, "action": "renewed",
         "reason": "Renewed 7 days for 1200 points", "points_cost": 1200},
        {"product_type": "rgs", "instance_id": 81400, "action": "skipped",
         "reason": "30 days remain; renewal is not due", "points_cost": 0}]}
    title, body = digest([], renewal)
    assert "points 6500, renewed 1, errors 0" in body
    assert "renew rgs 81359" in body and "81400" not in body


def test_digest_carries_renewal_error():
    title, body = digest([], {"error": "The Rainyun API is unreachable"})
    assert "renewal: The Rainyun API is unreachable" in body


def test_send_posts_json_and_reports_success(monkeypatch):
    calls = []

    def post(url, json=None, headers=None, timeout=None):
        calls.append((url, json, headers))
        return httpx.Response(200)

    monkeypatch.setattr("daily_checkin.notify.httpx.post", post)
    assert send("https://example.test/hook", "title", "body")
    assert calls == [("https://example.test/hook", {"title": "title", "body": "body"}, {})]


def test_send_fails_soft_on_transport_error(monkeypatch):
    def post(*args, **kwargs):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr("daily_checkin.notify.httpx.post", post)
    assert not send("https://example.test/hook", "title", "body")


def test_send_sends_only_string_header_values(monkeypatch):
    calls = []

    def post(url, json=None, headers=None, timeout=None):
        calls.append(headers)
        return httpx.Response(500)

    monkeypatch.setattr("daily_checkin.notify.httpx.post", post)
    monkeypatch.setenv("DAILY_CHECKIN_NOTIFY_HEADERS", '{"Authorization": "tok", "bad": [1]}')
    assert not send("https://example.test/hook", "title", "body")
    assert calls == [{"Authorization": "tok"}]
