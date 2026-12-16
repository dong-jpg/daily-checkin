import json
import sqlite3
from datetime import datetime, timezone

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


def test_retry_after_survives_midnight_and_restart(store, tmp_path):
    before_midnight = datetime(2026, 10, 30, 23, 59, tzinfo=timezone.utc).timestamp()
    assert store.begin_attempt("test", "7", "2026-10-30", before_midnight)
    store.record_result("test", "7", "2026-10-30", Observation("rate_limited", retry_after=3600),
                        before_midnight + 1)
    restarted = Store(tmp_path)
    assert not restarted.begin_attempt("test", "7", "2026-10-31", before_midnight + 61)
    assert restarted.receipt("test", "7", "2026-10-31") is None
    assert not restarted.begin_attempt("test", "7", "2026-10-31", before_midnight + 3600)
    assert restarted.begin_attempt("test", "7", "2026-10-31", before_midnight + 3601)
    assert restarted.receipt("test", "7", "2026-10-31")["attempts"] == 1


def test_today_observation_does_not_mask_previous_day_cooldown(store):
    store.record_result("test", "7", "2026-10-30", Observation("rate_limited", retry_after=3600), 1000)
    store.record_result("test", "7", "2026-10-31", Observation("due"), 1100)
    assert not store.begin_attempt("test", "7", "2026-10-31", 1101)
    assert store.receipt("test", "7", "2026-10-31")["attempts"] == 0
    assert store.begin_attempt("test", "7", "2026-10-31", 4600)


def test_previous_day_cooldown_is_scoped_to_site_and_uid(store):
    store.upsert_sites([SiteConfig("other", "Other", "https://other.example.com", expected_uid="7")])
    store.record_result("other", "7", "2026-10-30", Observation("rate_limited", retry_after=3600), 1000)
    store.record_result("test", "old", "2026-10-30", Observation("rate_limited", retry_after=3600), 1000)
    assert store.begin_attempt("test", "7", "2026-10-31", 1100)


def test_daily_attempt_limit_resets_after_previous_day_cooldown(store):
    for now in (1000, 2000, 3000):
        assert store.begin_attempt("test", "7", "2026-10-30", now)
        store.record_result("test", "7", "2026-10-30", Observation("failed"), now + 1)
    assert store.begin_attempt("test", "7", "2026-10-31", 3600)
    assert store.receipt("test", "7", "2026-10-31")["attempts"] == 1


def test_updates_increment_version_and_reject_sensitive_fields(store):
    site = store.update_site("test", enabled=False, solver="solverq")
    assert site.version == 2 and not site.enabled
    with pytest.raises(ValueError):
        store.update_site("test", origin="https://other.test")
    with pytest.raises(ValueError):
        store.update_site("test", expected_uid="8")


def test_lottery_preference_is_updateable_and_validated(store):
    site = store.update_site("test", lottery="free")
    assert site.lottery == "free"
    with pytest.raises(ValueError):
        store.update_site("test", lottery="jackpot")


def test_a_config_that_predates_lottery_adopts_the_builtin_default(store):
    store.upsert_sites([SiteConfig("k40", "K40", "https://k40.example", family="sub2api")])
    # Simulate a row written before the lottery field existed.
    db = sqlite3.connect(store.path)
    config = json.loads(db.execute("SELECT config FROM sites WHERE id='k40'").fetchone()[0])
    del config["lottery"]
    db.execute("UPDATE sites SET config=? WHERE id='k40'", (json.dumps(config),))
    db.commit()
    db.close()
    assert store.get_site("k40").lottery == "off"
    store.upsert_sites([SiteConfig("k40", "K40", "https://k40.example",
                                   family="sub2api", lottery="free")])
    assert store.get_site("k40").lottery == "free"
    # A preference the user actually set is never overwritten by the default.
    store.update_site("k40", lottery="bonus")
    store.upsert_sites([SiteConfig("k40", "K40", "https://k40.example",
                                   family="sub2api", lottery="free")])
    assert store.get_site("k40").lottery == "bonus"


def test_lottery_reports_are_per_site_and_replace_the_same_day(store):
    report = {"day": "2026-10-30", "mode": "free", "draws": 2, "items": [],
              "cost_free": 176.0, "cost_paid": 0.0, "cost_activity": 0.0,
              "won_free": 30.0, "won_paid": 0.0, "won_activity": 0.0,
              "stopped": "done", "error": None}
    store.record_lottery("test", "7", "2026-10-30", report, 1000)
    report["draws"] = 3
    store.record_lottery("test", "7", "2026-10-30", report, 2000)
    assert store.latest_lotteries()["test"]["draws"] == 3
    store.record_lottery("test", "7", "2026-10-31", {"day": "2026-10-31", "draws": 1}, 3000)
    assert store.latest_lotteries()["test"]["day"] == "2026-10-31"


def test_lottery_reports_reject_non_json_payloads(store):
    with pytest.raises(ValueError):
        store.record_lottery("test", "7", "2026-10-30", {"draws": float("nan")}, 1000)
    with pytest.raises(ValueError):
        store.record_lottery("test", "7", "", {}, 1000)
    assert store.latest_lotteries() == {}


def test_deleting_a_site_removes_its_lottery_reports(store):
    store.record_lottery("test", "7", "2026-10-30", {"day": "2026-10-30", "draws": 1}, 1000)
    store.delete_site("test")
    assert store.latest_lotteries() == {}


def test_bound_identity_cannot_change_silently(store):
    with pytest.raises(ValueError):
        store.bind_identity("test", "8")
    assert store.get_site("test").expected_uid == "7"


def test_delete_site_removes_config_receipts_and_cooldowns(store):
    store.begin_attempt("test", "7", "2026-10-30", 1000)
    store.record_result("test", "7", "2026-10-30",
                         Observation("rate_limited", retry_after=3600), 1001)
    store.delete_site("test")
    assert [site.id for site in store.list_sites()] == []
    assert store.latest_results() == {}
    assert store.receipt("test", "7", "2026-10-30") is None
    with pytest.raises(KeyError):
        store.get_site("test")


def test_delete_site_requires_known_site(store):
    with pytest.raises(KeyError):
        store.delete_site("missing")


def test_delete_then_reinsert_same_origin_starts_fresh(store):
    store.update_site("test", enabled=False)
    store.delete_site("test")
    store.upsert_sites([SiteConfig("test", "Test", "https://example.com")])
    site = store.get_site("test")
    assert site.enabled and site.version == 1 and site.expected_uid is None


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


def test_preflight_failure_counts_without_creating_pending(store):
    store.record_preflight_failure("test", "7", "2026-10-30", Observation("failed"), 1000)
    row = store.receipt("test", "7", "2026-10-30")
    assert row["state"] == "failed" and row["attempts"] == 1
    assert not store.can_attempt("test", "7", "2026-10-30", 1599)
    assert store.can_attempt("test", "7", "2026-10-30", 1601)


def test_preflight_failure_never_clears_ambiguous_mutation(store):
    store.begin_attempt("test", "7", "2026-10-30", 1000)
    store.record_preflight_failure("test", "7", "2026-10-30", Observation("failed"), 1001)
    assert store.receipt("test", "7", "2026-10-30")["state"] == "pending"


def test_atomic_claim_rechecks_config_version_and_enabled(store):
    version = store.get_site("test").version
    store.update_site("test", solver="pigeon")
    assert not store.begin_attempt("test", "7", "2026-10-30", 1000, expected_version=version)
    store.update_site("test", enabled=False)
    assert not store.begin_attempt("test", "7", "2026-10-30", 1000)


def test_read_cooldown_is_independent_of_mutation_admission(store, tmp_path):
    assert store.begin_attempt("test", "7", "2026-10-30", 1000)
    assert store.can_read("test", "7", 1001)
    store.record_result("test", "7", "2026-10-30", Observation("uncertain", retry_after=3600), 1010)
    restarted = Store(tmp_path)
    assert not restarted.can_read("test", "7", 4609)
    assert restarted.can_read("test", "7", 4610)
    assert not restarted.can_attempt("test", "7", "2026-10-30", 4610)


def test_read_cooldown_is_cross_day_and_scoped_to_site_and_uid(store):
    store.record_result("test", "7", "2026-10-30", Observation("rate_limited", retry_after=3600), 1000)
    store.record_result("test", "7", "2026-10-31", Observation("due"), 1100)
    assert not store.can_read("test", "7", 4599)
    assert store.can_read("test", "7", 4600)
    assert store.can_read("other", "7", 1100)
    assert store.can_read("test", "other", 1100)


def test_existing_database_gets_read_cooldowns_without_losing_receipts(store, tmp_path):
    assert store.begin_attempt("test", "7", "2026-10-30", 1000)
    with store._connection() as db:
        db.execute("DROP TABLE IF EXISTS cooldowns")
    restarted = Store(tmp_path)
    assert restarted.receipt("test", "7", "2026-10-30")["state"] == "pending"
    assert restarted.can_read("test", "7", 1001)
    restarted.record_result("test", "7", "2026-10-30", Observation("rate_limited"), 1100)
    assert not Store(tmp_path).can_read("test", "7", 1699)
    assert restarted.can_read("test", "7", 1700)


@pytest.mark.parametrize("confirmed", ["success", "already"])
@pytest.mark.parametrize("later", ["uncertain", "failed", "rate_limited", "already"])
def test_confirmed_receipts_are_monotonic_and_keep_reward(store, confirmed, later):
    assert store.begin_attempt("test", "7", "2026-10-30", 1000)
    store.record_result("test", "7", "2026-10-30", Observation(confirmed, reward=5), 1001)
    before = store.receipt("test", "7", "2026-10-30")
    store.record_result("test", "7", "2026-10-30", Observation(later), 1002)
    assert store.receipt("test", "7", "2026-10-30") == before
    assert not store.begin_attempt("test", "7", "2026-10-30", 5000)


def remove_read_cooldown_tracking(store, *, keep_table):
    with store._connection() as db:
        db.execute("DELETE FROM cooldowns" if keep_table else "DROP TABLE cooldowns")


@pytest.mark.parametrize("keep_table", [False, True])
@pytest.mark.parametrize("retry_after", [601, 3600])
def test_upgrade_recovers_long_wait_across_midnight_and_reopen(store, tmp_path, keep_table, retry_after):
    # Public writes produce the same uncertain receipt as the old POST-error path.
    admitted = datetime(2026, 10, 30, 15, 59, 50, tzinfo=timezone.utc).timestamp()
    assert store.begin_attempt("test", "7", "2026-10-30", admitted)
    store.record_result("test", "7", "2026-10-30", Observation("uncertain", retry_after=retry_after), admitted)
    original = store.receipt("test", "7", "2026-10-30")
    store.record_result("test", "7", "2026-10-31", Observation("due"), admitted + 30)
    remove_read_cooldown_tracking(store, keep_table=keep_table)
    deadline = admitted + retry_after
    for _ in range(3):
        upgraded = Store(tmp_path)
        assert upgraded.receipt("test", "7", "2026-10-30") == original
        assert not upgraded.can_read("test", "7", admitted + 1)
        assert not upgraded.can_read("test", "7", admitted + 60)
        assert not upgraded.can_read("test", "7", deadline - 1)
        assert upgraded.can_read("test", "7", deadline)
        assert not upgraded.can_attempt("test", "7", "2026-10-31", admitted + 60)
        assert upgraded.can_attempt("test", "7", "2026-10-31", deadline)


@pytest.mark.parametrize("keep_table", [False, True])
@pytest.mark.parametrize("state", ["pending", "uncertain"])
def test_upgrade_does_not_turn_default_mutation_wait_into_read_wait(store, tmp_path, keep_table, state):
    assert store.begin_attempt("test", "7", "2026-10-30", 1000)
    if state == "uncertain":
        store.record_result("test", "7", "2026-10-30", Observation("uncertain"), 1001)
    original = store.receipt("test", "7", "2026-10-30")
    assert original["retry_at"] == original["last_attempt"] + 600
    remove_read_cooldown_tracking(store, keep_table=keep_table)
    for _ in range(2):
        upgraded = Store(tmp_path)
        assert upgraded.receipt("test", "7", "2026-10-30") == original
        assert upgraded.can_read("test", "7", 1002)
        assert upgraded.can_read("test", "7", 1599)
        assert not upgraded.can_attempt("test", "7", "2026-10-30", 1600)


def test_upgrade_does_not_shorten_an_existing_read_cooldown(store, tmp_path):
    assert store.begin_attempt("test", "7", "2026-10-30", 1000)
    store.record_result("test", "7", "2026-10-30", Observation("success", reward=5, retry_after=3600), 1000)
    original = store.receipt("test", "7", "2026-10-30")
    # Immutable receipt evidence and a newer independent rate limit can differ.
    store.record_result("test", "7", "2026-10-30", Observation("rate_limited", retry_after=7200), 1100)
    assert store.receipt("test", "7", "2026-10-30") == original
    for _ in range(3):
        upgraded = Store(tmp_path)
        assert upgraded.receipt("test", "7", "2026-10-30") == original
        assert not upgraded.can_read("test", "7", 8299)
        assert upgraded.can_read("test", "7", 8300)


def test_upgrade_groups_legacy_deadlines_by_site_and_account(store, tmp_path):
    store.upsert_sites([SiteConfig("other", "Other", "https://other.example", expected_uid="7")])
    for site_id, wait in (("test", 3600), ("other", 7200)):
        assert store.begin_attempt(site_id, "7", "2026-10-30", 1000)
        store.record_result(site_id, "7", "2026-10-30", Observation("uncertain", retry_after=wait), 1000)
    remove_read_cooldown_tracking(store, keep_table=False)
    upgraded = Store(tmp_path)
    assert not upgraded.can_read("test", "7", 4599)
    assert upgraded.can_read("test", "7", 4600)
    assert not upgraded.can_read("other", "7", 8199)
    assert upgraded.can_read("other", "7", 8200)
    assert upgraded.can_read("test", "8", 1001)
    assert upgraded.can_read("unrelated", "7", 1001)
