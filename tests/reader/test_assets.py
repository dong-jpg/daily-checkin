"""Offline source contracts for the build-free local dashboard."""

from html.parser import HTMLParser
from pathlib import Path
import re

import pytest


STATIC = Path(__file__).parents[2] / "src" / "daily_checkin" / "reader" / "static"


class Document(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.elements = []
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))

    def by_id(self, name):
        return next(attrs for _, attrs in self.elements if attrs.get("id") == name)


@pytest.fixture
def assets():
    expected = ("index.html", "styles.css", "app.js")
    return {name: ((STATIC / name).read_text(encoding="utf-8")
                   if (STATIC / name).is_file() else "") for name in expected}


def test_all_dashboard_assets_exist(assets):
    assert all(assets.values()), "Dashboard assets must exist and contain source"


def test_dashboard_has_local_assets_and_accessible_document(assets):
    doc = Document(assets["index.html"])
    assert ('html', {"lang": "zh-CN"}) in doc.elements
    assert any(tag == "meta" and attrs.get("name") == "viewport"
               for tag, attrs in doc.elements)
    assert any(tag == "script" and attrs.get("src") == "static/app.js"
               and "defer" in attrs for tag, attrs in doc.elements)
    assert any(tag == "link" and attrs.get("href") == "static/styles.css"
               for tag, attrs in doc.elements)
    assert doc.by_id("notice")["role"] == "status"
    assert doc.by_id("main-content")
    assert "<noscript>" in assets["index.html"]


def test_every_control_is_explicit_and_separated(assets):
    doc = Document(assets["index.html"])
    actions = {attrs["data-action"] for _, attrs in doc.elements if "data-action" in attrs}
    assert actions == {
        "login", "bind", "diagnose", "start", "pause", "resume", "stop", "close",
        "refresh_summary", "recheck", "diagnostic_refresh", "diagnostic_new_tab",
        "diagnostic_restart",
    }
    for section in ("session-controls", "diagnostic-controls", "reading-controls"):
        assert doc.by_id(section)
    for _, attrs in doc.elements:
        if "data-action" in attrs:
            assert "disabled" in attrs
            assert attrs["type"] == "button"


def test_default_budgets_are_finite_and_all_inputs_are_labelled(assets):
    doc = Document(assets["index.html"])
    labels = {attrs["for"] for tag, attrs in doc.elements if tag == "label"}
    defaults = {"run-minutes": "20", "rest-after-minutes": "10",
                "rest-minutes": "5", "daily-minutes": "60"}
    for name, value in defaults.items():
        attrs = doc.by_id(name)
        assert attrs["value"] == value
        assert attrs["type"] == "number"
        assert attrs["min"] == "1"
        assert attrs["max"] == "1440"
        assert "required" in attrs
    for tag, attrs in doc.elements:
        if tag in {"input", "select"}:
            assert attrs["id"] in labels
    assert doc.by_id("source")
    assert doc.by_id("category-ids")


def test_evidence_layers_and_caveats_are_visible_without_javascript(assets):
    html = assets["index.html"]
    doc = Document(html)
    for name in ("observed-count", "acknowledged-count", "uncertain-count",
                 "summary-posts", "summary-topics", "summary-time", "summary-at",
                 "account-delta", "adapter-state", "restriction-state", "events"):
        assert doc.by_id(name)
    for text in ("DOM", "timing", "1 小时", "不保证", "未验证", "Asia/Shanghai"):
        assert text in html
    assert doc.by_id("export-link")["href"] == "api/export"


def test_assets_do_not_load_remote_resources_or_inline_handlers(assets):
    doc = Document(assets["index.html"])
    for _, attrs in doc.elements:
        assert not any(name.startswith("on") for name in attrs)
        for name in ("href", "src"):
            if name in attrs:
                assert not attrs[name].startswith(("http://", "https://", "//", "javascript:"))
    joined = "\n".join(assets.values())
    assert not re.search(r"https?://|@import|eval\(|new Function", joined)


def test_server_strings_are_rendered_only_as_text(assets):
    js = assets["app.js"]
    assert ".textContent" in js
    assert "document.createElement" in js
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert unsafe not in js
    assert "event.at" in js
    assert "event.post_numbers" in js


def test_controls_require_token_and_same_origin_json(assets):
    js = assets["app.js"]
    assert '"X-Reader-Token": token' in js
    assert '"Content-Type": "application/json"' in js
    assert 'credentials: "same-origin"' in js
    assert 'method: "POST"' in js
    assert 'JSON.stringify({ action, payload })' in js
    assert 'fetchJSON("api/control"' in js


def test_start_and_browser_reopening_require_confirmation(assets):
    js = assets["app.js"]
    assert 'action === "start"' in js
    assert 'action === "login"' in js
    assert 'action === "diagnostic_restart"' in js
    assert 'action === "diagnostic_new_tab"' in js
    assert 'status.browser_open !== true' in js
    assert "window.confirm(" in js
    assert "if (!confirmAction(action, payload)) return;" in js
    assert js.index("if (!confirmAction(action, payload)) return;") < js.index(
        'fetchJSON("api/control"'
    )


def test_start_payload_is_bounded_and_uses_explicit_options(assets):
    js = assets["app.js"]
    for key in ("max_run_seconds", "rest_after_seconds", "rest_seconds",
                "daily_budget_seconds", "category_ids"):
        assert key in js
    assert "Number.isSafeInteger" in js
    assert "Number.isFinite" in js
    assert "max_posts: null" in js
    assert "dwell_seconds: 3" in js
    assert '["latest", "unread"]' in js
    assert "categoryIds.length > 100" in js


def test_polling_is_single_flight_and_stops_after_bounded_failures(assets):
    js = assets["app.js"]
    assert "setInterval" not in js
    assert "if (pollPromise) return pollPromise;" in js
    assert "setTimeout(pollStatus" in js
    assert "MAX_POLL_FAILURES = 3" in js
    assert "pollFailures >= MAX_POLL_FAILURES" in js
    assert "2 ** pollFailures" in js
    assert "AbortController" in js
    assert 'window.addEventListener("pagehide"' in js


def test_bootstrap_only_performs_local_read_only_requests(assets):
    js = assets["app.js"]
    bootstrap = js.split("async function bootstrap()", 1)[1].split(
        '// Explicit user controls', 1
    )[0]
    assert 'fetchJSON("api/bootstrap")' in bootstrap
    assert "pollStatus()" in bootstrap
    assert "sendAction(" not in bootstrap
    assert 'method: "POST"' not in bootstrap
    assert "bootstrap();" in js


def test_unknown_values_are_not_coerced_into_zero(assets):
    js = assets["app.js"]
    assert 'typeof value === "number" && Number.isFinite(value)' in js
    assert 'return "--";' in js
    assert "counts.observed || 0" not in js
    assert "counts.acknowledged || 0" not in js
    assert "counts.uncertain || 0" not in js
    assert 'setText("adapter-state"' in js
    assert "button.disabled" in js


def test_unknown_restriction_disables_site_access(assets):
    js = assets["app.js"]
    assert "const restricted = status.restriction !== null;" in js
    assert "login: !running && !restricted" in js
    assert "start: !running && !restricted" in js


def test_passive_preflight_and_resumable_states_have_usable_controls(assets):
    js = assets["app.js"]
    html = assets["index.html"]
    assert "diagnose: open && Boolean(status.identity)" in js
    assert '"paused", "interrupted", "uncertain", "needs_user", "cooldown"' in js
    assert "resume: resumable.has(run.state)" in js
    assert "diagnostic_refresh: open && (!running || diagnosing)" in js
    assert "手动打开一个话题" in html
    assert "结束本次" in html
    assert "50 条" in html


def test_diagnostic_mode_uses_the_coordinator_mode_name(assets):
    assert 'diagnosing: "被动诊断"' in assets["app.js"]


def test_completed_diagnostics_do_not_permanently_disable_summary_refresh(assets):
    js = assets["app.js"]
    assert 'const diagnosing = run.state === "diagnosing" || (running &&' in js
    refresh = next(line for line in js.splitlines() if "refresh_summary: open" in line)
    assert "!diagnosing" in refresh
    assert "run.mode !==" not in refresh


def test_styles_include_responsive_focus_and_reduced_motion(assets):
    css = assets["styles.css"]
    for expected in ("--paper:", "--ink:", "--teal:", '"Noto Serif SC"',
                     "linear-gradient", ":focus-visible", "prefers-reduced-motion",
                     "@media", "grid-template-columns", "overflow-wrap"):
        assert expected in css
