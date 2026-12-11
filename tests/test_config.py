from dataclasses import asdict
from datetime import datetime, timezone

import pytest

from daily_checkin.catalog import builtin_sites
from daily_checkin.config import import_backup, normalize_origin, site_day, validate_request_path
from daily_checkin.models import SiteConfig


def backup_row(url="https://example.com/", *, health="healthy", disabled=False, auto=True, uid=7):
    return {
        "site_name": "Example",
        "site_url": url,
        "site_type": "new-api",
        "health": {"status": health},
        "disabled": disabled,
        "account_info": {"id": uid, "access_token": "DO-NOT-COPY", "username": "private"},
        "notes": "PRIVATE-NOTE",
        "checkIn": {"automaticExecutionEnabled": auto, "customCheckIn": {"url": "https://evil.test"}},
    }


def test_backup_filters_health_disabled_and_secrets():
    rows = [backup_row(), backup_row("https://bad.test", health="warning"),
            backup_row("https://off.test", disabled=True)]
    report = import_backup({"accounts": {"accounts": rows}})
    assert report.imported == 1
    assert report.skipped_disabled == report.skipped_unhealthy == 1
    assert report.sites[0].expected_uid == "7"
    assert report.sites[0].origin == "https://example.com"
    assert "DO-NOT-COPY" not in repr(report)
    assert "PRIVATE-NOTE" not in repr(report)
    assert "evil.test" not in repr(report)


def test_backup_preserves_disabled_automation():
    report = import_backup({"accounts": {"accounts": [backup_row(auto=False)]}})
    assert not report.sites[0].enabled


def test_builtin_route_precedence_and_deduplication():
    report = import_backup({"accounts": {"accounts": [backup_row("https://agentrouter.org"),
                                                       backup_row("https://agentrouter.org/")]}})
    assert len(report.sites) == 1
    assert report.duplicates == 1
    assert report.sites[0].family == "agentrouter"
    assert report.sites[0].id == "agentrouter"


def test_duplicate_conflicting_account_does_not_choose_silently():
    report = import_backup({"accounts": {"accounts": [backup_row(uid=7), backup_row(uid=8)]}})
    assert not report.sites
    assert report.warnings


def test_builtin_nineteen_unique_routes():
    sites = builtin_sites()
    assert len(sites) == 19
    assert len({s.id for s in sites}) == len({s.origin for s in sites}) == 19
    lookup = {s.id: s for s in sites}
    assert lookup["anyrouter"].timezone == "UTC"
    assert lookup["sidrune"].status_path == "/api/v1/welfare/records"
    assert lookup["luckyg"].checkin_path == "/api/user/daily"
    assert lookup["altare"].timezone == "UTC"
    assert lookup["altare"].status_path == "/api/tenants/{tenant}/rewards"
    assert all(s.expected_uid is None for s in sites)


@pytest.mark.parametrize("value", ["http://example.com", "https://u:p@example.com", "https://localhost",
                                    "https://127.0.0.1", "https://[::1]", "https://192.168.1.2",
                                    "https://example.com?key=x", "file:///c:/passwords", "https://x.local"])
def test_unsafe_origins_rejected(value):
    with pytest.raises(ValueError):
        normalize_origin(value)


def test_origin_normalization():
    assert normalize_origin("https://EXAMPLE.com:443/path/") == "https://example.com"


@pytest.mark.parametrize("host", [
    "127.1", "0x7f.0.0.1", "0177.0.0.1", "127.0.1", "127.000.000.001",
    "127.0.0.0x1", "127.1.", "0x8.0x8.0x8.0x8", "010.010.010.010", "8.8.2056",
    "example.123", "example.0x7f", "example.0x",
])
def test_noncanonical_numeric_origins_are_rejected(host):
    with pytest.raises(ValueError):
        normalize_origin("https://" + host)


@pytest.mark.parametrize("host", ["8.8.8.8", "1.1.1.1", "example.com", "api2.example.com",
                                 "127.1.example.com", "0x7f.example.com"])
def test_public_canonical_ip_and_domain_origins_are_preserved(host):
    assert normalize_origin("https://" + host) == "https://" + host


@pytest.mark.parametrize("value", ["//evil.test/x", "https://evil.test/x", "/api/../token", "/api/%2e%2e/token",
                                    "/api\\evil", "/api/user#secret", "api/user", "/api/\nuser"])
def test_unsafe_request_paths_rejected(value):
    with pytest.raises(ValueError):
        validate_request_path(value)


def test_valid_path_with_query():
    assert validate_request_path("/api/user/checkin?month=2026-10") == "/api/user/checkin?month=2026-10"


def test_site_local_day_not_host_date():
    when = datetime(2026, 10, 30, 1, tzinfo=timezone.utc)
    site = SiteConfig("test", "Test", "https://example.com", timezone="America/Los_Angeles")
    assert site_day(site, when) == "2026-10-29"


def test_malformed_backup_is_safe():
    with pytest.raises(ValueError):
        import_backup({"accounts": "secret"})


def test_invalid_rows_skip_without_echoing_content():
    row = backup_row("https://u:DO-NOT-COPY@example.com")
    report = import_backup({"accounts": {"accounts": [row]}})
    assert not report.sites
    assert "DO-NOT-COPY" not in repr(report)


def test_site_serialization_has_no_secret_slots():
    assert not ({"access_token", "cookie", "password"} & asdict(builtin_sites()[0]).keys())
