import pytest

from daily_checkin.models import Observation, SiteConfig
from daily_checkin.storage import Store


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path)
    db.upsert_sites([SiteConfig("test", "Test", "https://example.com", expected_uid="7")])
    return db


def test_pending_survives_restart_and_cannot_reclaim(store, tmp_path):
    assert store.begin_attempt("test", "7", "2026-10-30", 1000)
    other = Store(tmp_path)
    assert other.receipt("test", "7", "2026-10-30")["state"] == "pending"
    assert not other.begin_attempt("test", "7", "2026-10-30", 2000)


def test_uncertain_is_not_automatically_replayed(store):
    assert store.begin_attempt("test", "7", "2026-10-30", 1000)
    store.record_result("test", "7", "2026-10-30", Observation("uncertain"), 1001)
    assert not store.begin_attempt("test", "7", "2026-10-30", 4000)


def test_confirmed_success_blocks_repeat_but_not_next_day(store):
    store.record_result("test", "7", "2026-10-30", Observation("success", reward=12), 1000)
    assert not store.begin_attempt("test", "7", "2026-10-30", 2000)
    assert store.begin_attempt("test", "7", "2026-10-31", 5000)


def test_retry_cooldown_and_daily_limit(store):
    for index in range(3):
        at = 1000 + index * 1000
        assert store.begin_attempt("test", "7", "2026-10-30", at)
        store.record_result("test", "7", "2026-10-30", Observation("failed"), at + 1)
        assert not store.begin_attempt("test", "7", "2026-10-30", at + 599)
    assert not store.begin_attempt("test", "7", "2026-10-30", 10000)


def test_retry_after_is_respected(store):
    store.begin_attempt("test", "7", "2026-10-30", 1000)
    store.record_result("test", "7", "2026-10-30", Observation("rate_limited", retry_after=3600), 1001)
    assert not store.begin_attempt("test", "7", "2026-10-30", 3000)
    assert store.begin_attempt("test", "7", "2026-10-30", 4602)


def test_updates_increment_version_and_reject_sensitive_fields(store):
    site = store.update_site("test", enabled=False, solver="solverq")
    assert site.version == 2 and not site.enabled
    with pytest.raises(ValueError):
        store.update_site("test", origin="https://other.test")
    with pytest.raises(ValueError):
        store.update_site("test", expected_uid="8")


def test_bound_identity_cannot_change_silently(store):
    with pytest.raises(ValueError):
        store.bind_identity("test", "8")
    assert store.get_site("test").expected_uid == "7"


def test_import_merges_origin_preserving_known_routes(store):
    store.upsert_sites([SiteConfig("backup-test", "Imported", "https://example.com", family="anyrouter",
                                 source="backup", expected_uid="7", enabled=False)])
    sites = store.list_sites()
    assert len(sites) == 1
    assert sites[0].id == "test" and sites[0].family == "newapi"
    assert not sites[0].enabled


def test_conflicting_import_is_transactional(store):
    with pytest.raises(ValueError):
        store.upsert_sites([SiteConfig("conflict", "Bad", "https://example.com", expected_uid="9")])
    assert store.get_site("test").expected_uid == "7"


def test_mutation_claim_is_bound_to_current_uid(store):
    with pytest.raises(ValueError):
        store.begin_attempt("test", "999", "2026-10-30", 1000)


def test_latest_result_contains_safe_fields(store):
    store.record_result("test", "7", "2026-10-30", Observation("already", "Already checked"), 1000)
    result = store.latest_results()["test"]
    assert result["state"] == "already"
    assert "uid" not in result and "expected_uid" not in result


def test_observation_preserves_attempt_count(store):
    store.begin_attempt("test", "7", "2026-10-30", 1000)
    store.record_result("test", "7", "2026-10-30", Observation("uncertain"), 1001)
    store.record_result("test", "7", "2026-10-30", Observation("already"), 1002)
    assert store.receipt("test", "7", "2026-10-30")["attempts"] == 1
