"""Temporary SQLite only; reuse S3a's synthetic envelopes and pure helpers."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier

import pytest
import requests

from src.triggers.announcement_admission import StateUpdates
from src.triggers.announcement_store import (
    AnnouncementConflict,
    AnnouncementStore,
    stable_rule_key,
)
from tests.triggers.test_announcement_admission import (
    SLOT,
    VERSION,
    document,
    run,
)
from tests.triggers.test_announcement_admission import (
    rule as sample_rule,
)


@pytest.fixture(autouse=True)
def no_network_or_fetchers(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("S3b must never fetch or send")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    from src.data.announcement_fetcher import AnnouncementFetcher

    monkeypatch.setattr(AnnouncementFetcher, "__init__", forbidden)


@pytest.fixture
def store(tmp_path):
    return AnnouncementStore(tmp_path / "announcements.sqlite")


def create(store, *, owner="owner", request="request-1", template=None, **kwargs):
    template = template or sample_rule()
    return store.create_rule(
        owner,
        template.binding.spec,
        template.binding.identities,
        template.routes,
        request,
        at=SLOT,
        **kwargs,
    )


def proposal(store, record, *, slot=SLOT, ids=("a", "b"), day=None):
    binding = record.admission_rule
    docs = [
        document(
            binding,
            id=id,
            title=f"资产注入项目{id}",
            day=slot.date() if day is None else day,
        )
        for id in ids
    ]
    return run([binding], docs, slot=slot, state=store.load_state(record.rule_key))


def persist(store, record, **kwargs):
    result = proposal(store, record, **kwargs)
    store.apply_admission(record.rule_key, result, at=kwargs.get("slot", SLOT))
    return result


def batch(store, key=None):
    rows = store.snapshot()["announcement_batches"]
    return next(r for r in rows if key is None or r["batch_id"] == key)


@pytest.mark.parametrize("path", [None, "", " ", ":memory:", "file:test?mode=memory"])
def test_explicit_file_required(path):
    with pytest.raises((ValueError, TypeError)):
        AnnouncementStore(path)


def test_constructor_has_no_default():
    with pytest.raises(TypeError):
        AnnouncementStore()


def test_additive_tables_and_reopen_leave_existing_trigger_schema_untouched(tmp_path):
    path = tmp_path / "shared.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE trigger_existing (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO trigger_existing VALUES ('legacy','unchanged')")
        before = db.execute(
            "SELECT sql FROM sqlite_master WHERE name='trigger_existing'"
        ).fetchone()
    store = AnnouncementStore(path)
    record = create(store)
    reopened = AnnouncementStore(path)
    assert reopened.load_rule("owner", 1) == record
    assert reopened.list_active_rules() == (record.admission_rule,)
    assert reopened.snapshot() == store.snapshot()
    with sqlite3.connect(path) as db:
        assert (
            db.execute(
                "SELECT sql FROM sqlite_master WHERE name='trigger_existing'"
            ).fetchone()
            == before
        )
        assert db.execute("SELECT * FROM trigger_existing").fetchall() == [
            ("legacy", "unchanged")
        ]
        names = {
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert names == {
        "trigger_existing",
        "announcement_rules",
        "announcement_states",
        "announcement_batches",
        "announcement_admissions",
        "announcement_releases",
    }


def test_create_request_idempotence_conflicts_and_owner_local_numbers(store):
    original = create(store)
    assert create(store) == original
    assert create(store, number=1) == original
    with pytest.raises(AnnouncementConflict, match="request_key_payload_conflict"):
        create(store, label="different")
    with pytest.raises(AnnouncementConflict, match="owner_rule_number_conflict"):
        create(store, number=1, request="different")
    with pytest.raises(AnnouncementConflict, match="request_key_payload_conflict"):
        create(store, number=2)
    other_owner = create(store, owner="another")
    second = create(store, request="second")
    assert other_owner.number == 1 and second.number == 2
    assert len({r.rule_key for r in (original, other_owner, second)}) == 3
    assert original.rule_key == stable_rule_key("owner", 1)


def test_creation_receipt_survives_label_edit_and_soft_delete(store):
    original = create(store)
    changed = store.update("owner", 1, expected_revision=1, label="new label", at=SLOT)
    assert changed.revision == 2
    assert create(store) == changed
    deleted = store.delete("owner", 1, at=SLOT)
    assert create(store) == deleted
    assert deleted.rule_key == original.rule_key


@pytest.mark.parametrize(
    "case",
    [
        "inferred",
        "different_rule",
        "tampered_hash",
        "missing_routes",
        "conflicting_routes",
    ],
)
def test_definition_validation_before_any_write(store, case):
    valid = sample_rule()
    scope, routes = valid.binding.identities, valid.routes
    if case == "inferred":
        from src.triggers.announcement_identity import preview_rule_identities
        from tests.triggers.test_announcement_admission import RECORDS

        scope = preview_rule_identities(
            valid.binding.spec, {}, observed_at=SLOT, records=RECORDS
        )
    elif case == "different_rule":
        scope = sample_rule(keywords=["other"]).binding.identities
    elif case == "tampered_hash":
        scope = replace(scope, sha256="0" * 64)
    elif case == "missing_routes":
        routes = ()
    else:
        routes = routes * 2
    before = store.snapshot()
    with pytest.raises(ValueError):
        store.create_rule("owner", valid.binding.spec, scope, routes, "bad", at=SLOT)
    assert store.snapshot() == before


def test_approved_alias_catalog_and_identity_roundtrip(store):
    original = create(
        store,
        template=sample_rule(
            topics=["asset_injection"], keywords=[], synonyms_version=VERSION
        ),
    )
    reopened = AnnouncementStore(store.path).load_rule("owner", 1)
    assert reopened == original
    assert reopened.spec.selection.alias_locks
    assert reopened.identity_scope.rule_hash == reopened.spec.sha256


def test_atomic_admission_reopen_preserves_state_batch_and_evidence(store):
    record = create(store)
    result = persist(store, record)
    reopened = AnnouncementStore(store.path)
    assert reopened.snapshot() == store.snapshot()
    state = reopened.load_state(record.rule_key)
    assert len(state["batches"]) == len(state["quotas"]) == 1
    assert len(state["occurrences"]) == 2
    row = batch(reopened)
    assert row["status"] == "immediate" and row["eligibility"] == "eligible"
    assert row["submitted_run_id"] is row["submitted_at"] is None
    assert (
        json.loads(row["members_json"]) == state["batches"][row["batch_id"]]["members"]
    )
    assert len(reopened.snapshot()["announcement_admissions"]) == 2
    assert {d.batch_id for d in result.decisions} == {row["batch_id"]}


def test_stale_or_duplicate_proposal_never_partially_writes(store):
    record = create(store)
    first = proposal(store, record)
    competitor = proposal(store, record, ids=("c",))
    store.apply_admission(record.rule_key, first, at=SLOT)
    before = store.snapshot()
    for result in (first, competitor):
        with pytest.raises(
            AnnouncementConflict, match="stale_admission_state_snapshot"
        ):
            store.apply_admission(record.rule_key, result, at=SLOT)
        assert store.snapshot() == before
    replay = proposal(store, record)
    assert all(d.status == "suppressed" for d in replay.decisions)
    store.apply_admission(record.rule_key, replay, at=SLOT)
    assert len(store.snapshot()["announcement_batches"]) == 1
    audit_count = len(store.snapshot()["announcement_admissions"])
    store.apply_admission(record.rule_key, replay, at=SLOT)
    assert len(store.snapshot()["announcement_admissions"]) == audit_count


def test_sql_failure_after_state_update_rolls_back_every_table(store):
    record = create(store)
    result = proposal(store, record)
    before = store.snapshot()
    with sqlite3.connect(store.path) as db:
        db.execute("""CREATE TRIGGER test_batch_failure BEFORE INSERT ON announcement_batches
                      BEGIN SELECT RAISE(ABORT,'injected batch failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="injected batch failure"):
        store.apply_admission(record.rule_key, result, at=SLOT)
    assert store.snapshot() == before
    with sqlite3.connect(store.path) as db:
        db.execute("DROP TRIGGER test_batch_failure")
    store.apply_admission(record.rule_key, result, at=SLOT)
    assert len(store.pending_batches()) == 1


def test_bad_batch_member_rollback_even_after_cas_write(store):
    record = create(store)
    result = proposal(store, record)
    changes = result.state_updates.to_dict()
    next(iter(changes["batches"].values()))["members"][0]["decision"]["status"] = (
        "waiting"
    )
    invalid = replace(
        result,
        state_updates=StateUpdates(result.state_updates.base_hash, json.dumps(changes)),
    )
    before = store.snapshot()
    with pytest.raises(ValueError, match="batch_member_contract_mismatch"):
        store.apply_admission(record.rule_key, invalid, at=SLOT)
    assert store.snapshot() == before


def test_per_rule_state_rejects_cross_rule_result_and_old_revision(store):
    one, two = create(store), create(store, request="two")
    result = proposal(store, one)
    before = store.snapshot()
    with pytest.raises(
        AnnouncementConflict, match="admission_rule_or_revision_mismatch"
    ):
        store.apply_admission(two.rule_key, result, at=SLOT)
    assert store.snapshot() == before
    store.update("owner", 1, expected_revision=1, label="new", at=SLOT)
    after = store.snapshot()
    with pytest.raises(
        AnnouncementConflict, match="admission_rule_or_revision_mismatch"
    ):
        store.apply_admission(one.rule_key, result, at=SLOT)
    assert store.snapshot() == after


def test_immediate_waiting_due_query_is_inclusive_and_never_claims(store):
    record = create(store)
    persist(store, record, ids=("a",))
    persist(store, record, ids=("b",), slot=SLOT + timedelta(hours=1))
    all_rows = store.pending_batches()
    assert {r["status"] for r in all_rows} == {"immediate", "waiting"}
    before = store.snapshot()
    assert len(store.due_batches(SLOT - timedelta(microseconds=1))) == 0
    assert len(store.due_batches(SLOT)) == 1
    assert (
        len(store.due_batches(SLOT + timedelta(days=1) - timedelta(microseconds=1)))
        == 1
    )
    assert len(store.due_batches(SLOT + timedelta(days=1))) == 2
    assert store.snapshot() == before


def test_pause_resume_send_accepted_keeps_due_members_and_state(store):
    record = create(store)
    persist(store, record)
    before = batch(store)
    state = store.load_state(record.rule_key)
    paused = store.pause("owner", 1, at=SLOT)
    assert paused.state == "paused" and paused.revision == 2
    assert not store.list_active_rules() and not store.due_batches(
        SLOT + timedelta(days=2)
    )
    assert len(store.pending_batches(eligibility="paused_review")) == 1
    with pytest.raises(AnnouncementConflict, match="resume_pending_policy_required"):
        store.resume("owner", 1, at=SLOT)
    reopened = AnnouncementStore(store.path)
    resumed = reopened.resume(
        "owner", 1, pending_policy="send_accepted", at=SLOT + timedelta(days=2)
    )
    assert resumed.state == "active" and resumed.revision == 3
    after = batch(reopened)
    assert after == before
    assert reopened.load_state(record.rule_key) == state
    assert len(reopened.due_batches(SLOT + timedelta(days=2))) == 1


def test_discard_terminal_cancellation_and_resume_without_backlog(store):
    record = create(store)
    persist(store, record)
    before = batch(store)
    store.pause("owner", 1, at=SLOT)
    store.resume("owner", 1, pending_policy="discard_accepted", at=SLOT)
    cancelled = batch(store)
    assert cancelled["eligibility"] == "cancelled"
    assert cancelled["members_json"] == before["members_json"]
    assert not store.pending_batches(eligibility="eligible") and not store.due_batches(
        SLOT
    )
    store.pause("owner", 1, at=SLOT)
    store.resume("owner", 1, at=SLOT)
    assert batch(store)["eligibility"] == "cancelled"
    assert store.load_state(record.rule_key)["batches"]


def test_pause_and_delete_do_not_change_submitted_batches(store):
    record = create(store)
    persist(store, record, ids=("a",))
    first = batch(store)
    submitted = store.mark_batch_submitted(first["batch_id"], "run-1", SLOT)
    persist(store, record, ids=("b",), slot=SLOT + timedelta(hours=1))
    store.pause("owner", 1, at=SLOT)
    assert batch(store, first["batch_id"]) == submitted
    store.delete("owner", 1, at=SLOT)
    assert batch(store, first["batch_id"]) == submitted
    assert store.pending_batches()[0]["eligibility"] == "cancelled"
    assert store.load_rule("owner", 1).state == "deleted"
    assert not store.list_active_rules() and not store.due_batches(
        SLOT + timedelta(days=10)
    )
    with pytest.raises(AnnouncementConflict, match="terminal_rule_state"):
        store.resume("owner", 1, at=SLOT)


def test_label_update_preserves_confirmed_spec_state_batches_and_quota(store):
    record = create(store)
    persist(store, record)
    state, batches = (
        store.load_state(record.rule_key),
        store.snapshot()["announcement_batches"],
    )
    updated = store.update("owner", 1, expected_revision=1, label="展示名", at=SLOT)
    assert updated.label == "展示名" and updated.revision == 2
    assert updated.rule_key == record.rule_key and updated.spec == record.spec
    assert updated.identity_scope == record.identity_scope
    assert store.load_state(record.rule_key) == state
    assert store.snapshot()["announcement_batches"] == batches
    assert (
        store.update("owner", 1, expected_revision=2, label="展示名", at=SLOT)
        == updated
    )
    with pytest.raises(AnnouncementConflict, match="rule_revision_changed"):
        store.update("owner", 1, expected_revision=1, label="stale", at=SLOT)


def test_semantic_update_blocked_until_backlog_discarded_then_revalidated(store):
    record = create(store)
    persist(store, record)
    new = sample_rule(keywords=["其他公告"])

    def edit(revision):
        return store.update(
            "owner",
            1,
            expected_revision=revision,
            spec=new.binding.spec,
            identity_scope=new.binding.identities,
            action_routes=new.routes,
            at=SLOT,
        )

    before = store.snapshot()
    with pytest.raises(
        AnnouncementConflict, match="semantic_update_blocked_by_pending_batches"
    ):
        edit(1)
    assert store.snapshot() == before
    store.pause("owner", 1, at=SLOT)
    with pytest.raises(
        AnnouncementConflict, match="semantic_update_blocked_by_pending_batches"
    ):
        edit(2)
    store.resume("owner", 1, pending_policy="discard_accepted", at=SLOT)
    updated = edit(3)
    assert updated.revision == 4 and updated.rule_key == record.rule_key
    assert updated.spec == new.binding.spec
    assert batch(store)["eligibility"] == "cancelled"
    assert store.load_state(record.rule_key)["occurrences"]
    with pytest.raises(
        ValueError, match="confirmed_identity_for_current_spec_required"
    ):
        store.update("owner", 1, expected_revision=4, spec=record.spec, at=SLOT)


def test_changed_action_requires_new_authenticated_route_after_history(store):
    record = create(store)
    persist(store, record)
    store.mark_batch_submitted(batch(store)["batch_id"], "run-1", SLOT)
    new = sample_rule(actions=[{"kind": "brief"}])
    reused = (replace(new.routes[0], route_key=record.action_routes[0].route_key),)
    with pytest.raises(AnnouncementConflict, match="persisted_action_route_conflict"):
        store.update(
            "owner",
            1,
            expected_revision=1,
            spec=new.binding.spec,
            identity_scope=new.binding.identities,
            action_routes=reused,
            at=SLOT,
        )
    updated = store.update(
        "owner",
        1,
        expected_revision=1,
        spec=new.binding.spec,
        identity_scope=new.binding.identities,
        action_routes=new.routes,
        at=SLOT,
    )
    assert updated.revision == 2


def test_submission_is_idempotent_run_bound_and_preserves_eligibility(store):
    record = create(store)
    persist(store, record)
    id = batch(store)["batch_id"]
    first = store.mark_batch_submitted(id, "run-1", SLOT)
    retry = store.mark_batch_submitted(id, "run-1", SLOT + timedelta(days=1))
    assert retry == first and retry["eligibility"] == "eligible"
    assert retry["status"] == "immediate"
    assert not store.pending_batches() and not store.due_batches(
        SLOT + timedelta(days=1)
    )
    with pytest.raises(
        AnnouncementConflict, match="batch_already_submitted_to_other_run"
    ):
        store.mark_batch_submitted(id, "run-2", SLOT)
    assert batch(AnnouncementStore(store.path)) == first


def test_future_and_paused_cancelled_batch_cannot_be_marked_submitted(store):
    record = create(store)
    persist(store, record, day=(SLOT - timedelta(days=1)).date())
    id = batch(store)["batch_id"]
    with pytest.raises(AnnouncementConflict, match="batch_not_due"):
        store.mark_batch_submitted(id, "run", SLOT)
    store.pause("owner", 1, at=SLOT)
    with pytest.raises(AnnouncementConflict, match="batch_not_eligible"):
        store.mark_batch_submitted(id, "run", SLOT + timedelta(days=1))
    store.resume("owner", 1, pending_policy="discard_accepted", at=SLOT)
    with pytest.raises(AnnouncementConflict, match="batch_not_eligible"):
        store.mark_batch_submitted(id, "run", SLOT + timedelta(days=1))


def test_pause_serializes_against_inflight_admission(store):
    record = create(store)
    inflight = proposal(store, record)
    store.pause("owner", 1, at=SLOT)
    paused = store.snapshot()
    with pytest.raises(AnnouncementConflict, match="rule_not_active"):
        store.apply_admission(record.rule_key, inflight, at=SLOT)
    assert store.snapshot() == paused
    store.resume("owner", 1, at=SLOT)
    with pytest.raises(
        AnnouncementConflict, match="admission_rule_or_revision_mismatch"
    ):
        store.apply_admission(record.rule_key, inflight, at=SLOT)


def test_concurrent_create_retries_allocate_once(store):
    barrier = Barrier(2)

    def worker(_):
        barrier.wait(timeout=10)
        return create(store)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = tuple(pool.map(worker, range(2)))
    assert first == second
    assert len(store.snapshot()["announcement_rules"]) == 1


def test_concurrent_cas_only_one_round_reserves_quota(store):
    record = create(store)
    results = [proposal(store, record, ids=(str(i),)) for i in range(2)]
    barrier = Barrier(2)

    def worker(result):
        barrier.wait(timeout=10)
        try:
            store.apply_admission(record.rule_key, result, at=SLOT)
            return "applied"
        except AnnouncementConflict as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(worker, results))
    assert sorted(outcomes) == ["applied", "stale_admission_state_snapshot"]
    assert (
        len(store.pending_batches())
        == len(store.load_state(record.rule_key)["quotas"])
        == 1
    )


def test_ended_rule_filtered_history_preserved(store):
    record = create(store)
    persist(store, record)
    ended = store.end("owner", 1, at=SLOT)
    assert ended.state == "ended" and not store.list_active_rules()
    assert batch(store)["eligibility"] == "cancelled"
    with pytest.raises(AnnouncementConflict, match="terminal_rule_state"):
        store.update("owner", 1, expected_revision=2, label="no", at=SLOT)


def test_corrupt_state_hash_refuses_admission(store):
    record = create(store)
    result = proposal(store, record)
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE announcement_states SET base_hash='corrupt'")
    with pytest.raises(
        AnnouncementConflict, match="stored_admission_state_hash_mismatch"
    ):
        store.apply_admission(record.rule_key, result, at=SLOT)
    assert not store.pending_batches()


def test_audit_failure_rolls_back_state_and_already_inserted_batches(store):
    record = create(store)
    result = proposal(store, record)
    before = store.snapshot()
    with sqlite3.connect(store.path) as db:
        db.execute("""CREATE TRIGGER test_audit_failure BEFORE INSERT ON announcement_admissions
                      BEGIN SELECT RAISE(ABORT,'injected audit failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="injected audit failure"):
        store.apply_admission(record.rule_key, result, at=SLOT)
    assert store.snapshot() == before


def test_immutable_quota_rewrite_fails_without_side_effects(store):
    record = create(store)
    persist(store, record)
    result = proposal(store, record, ids=("new",), slot=SLOT + timedelta(hours=1))
    changes = result.state_updates.to_dict()
    key, value = next(iter(store.load_state(record.rule_key)["quotas"].items()))
    changes["quotas"][key] = {**value, "batch_id": "different-batch"}
    invalid = replace(
        result,
        state_updates=StateUpdates(result.state_updates.base_hash, json.dumps(changes)),
    )
    before = store.snapshot()
    with pytest.raises(
        AnnouncementConflict, match="immutable_admission_record_changed"
    ):
        store.apply_admission(record.rule_key, invalid, at=SLOT)
    assert store.snapshot() == before


def test_concurrent_submission_records_only_one_run(store):
    record = create(store)
    persist(store, record)
    id = batch(store)["batch_id"]
    barrier = Barrier(2)

    def worker(run_id):
        barrier.wait(timeout=10)
        try:
            store.mark_batch_submitted(id, run_id, SLOT)
            return "submitted"
        except AnnouncementConflict as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(worker, ["run-1", "run-2"]))
    assert sorted(outcomes) == ["batch_already_submitted_to_other_run", "submitted"]
    assert batch(store)["submitted_run_id"] in {"run-1", "run-2"}


def test_required_times_and_update_revision_cannot_default_silently(store):
    create(store)
    with pytest.raises(ValueError, match="positive_expected_revision_required"):
        store.update("owner", 1, expected_revision=None, label="new")
    with pytest.raises(ValueError, match="explicit_due_query_time_required"):
        store.due_batches(None)
    with pytest.raises(ValueError, match="explicit_submission_time_required"):
        store.mark_batch_submitted("unknown", "run", None)
