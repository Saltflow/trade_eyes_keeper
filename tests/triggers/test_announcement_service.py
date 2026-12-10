"""S4a offline E2E; official P/N/B titles, synthetic replay dates/identities.

No real fetcher/report/mail execution. Callback ledger models the REQUIRED
request_id deduplication contract, including a run created before an exception.
"""

import json
import smtplib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from threading import Barrier

import pytest
import requests

from src.triggers.announcement_payload import build_report_payload, payload_hash
from src.triggers.announcement_service import create_rule, run_slot
from src.triggers.announcement_store import AnnouncementConflict, AnnouncementStore
from tests.triggers.test_announcement_admission import SLOT, VERSION, fixtures
from tests.triggers.test_announcement_admission import rule as sample_rule
from tests.triggers.test_announcement_store import create, persist


@pytest.fixture(autouse=True)
def no_real_external_calls(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("S4a must not access network, send mail or submit a real report")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(smtplib, "SMTP", forbidden)
    monkeypatch.setattr(smtplib, "SMTP_SSL", forbidden)
    from src.data.announcement_fetcher import AnnouncementFetcher

    monkeypatch.setattr(AnnouncementFetcher, "__init__", forbidden)


@pytest.fixture
def store(tmp_path):
    return AnnouncementStore(tmp_path / "announcement-service.sqlite")


def topic():
    return sample_rule(
        topics=["asset_injection"], keywords=[], synonyms_version=VERSION
    )


def register(store, template=None, number=1):
    template = template or topic()
    return create_rule(
        store,
        owner="owner",
        number=number,
        label="资产注入观察",
        spec=template.binding.spec,
        identity_scope=template.binding.identities,
        action_routes=template.routes,
        request_key=f"request-{number}",
        now=SLOT,
    )


def official_title(purpose, day=None):
    row = deepcopy(fixtures()[purpose])
    row["publication_date"] = (day or SLOT.date()).isoformat()
    row["date"] = row["publication_date"]
    row["synthetic_replay_date"] = True
    return row


def synthetic(id, day=None):
    return {
        "announcement_id": id,
        "title": f"资产注入项目{id}公告",
        "date": (day or SLOT.date()).isoformat(),
        "url": f"https://example.test/{id}",
        "synthetic": True,
    }


class FakeFetcher:
    def __init__(self, items=(), trace=None):
        self.items, self.calls, self.trace = list(items), [], trace

    def fetch_announcements_status(self, codes, start, end, *, observed_at):
        self.calls.append((codes, start, end, observed_at))
        if self.trace is not None:
            self.trace.append("fetch")
        return {
            "000958": {
                "available": True,
                "source": "cninfo",
                "items": deepcopy(self.items),
                "error": None,
                "coverage_start": start,
                "coverage_end": end,
            }
        }


class IdempotentSubmit:
    def __init__(self, *, throw_after_create=False, trace=None):
        self.calls, self.runs, self.payloads = [], {}, {}
        self.throw_after_create, self.trace = throw_after_create, trace

    def __call__(self, payload, request_id):
        self.calls.append((deepcopy(payload), request_id))
        if self.trace is not None:
            self.trace.append("submit:" + payload["kind"])
        if request_id in self.payloads:
            assert self.payloads[request_id] == payload
        else:
            self.payloads[request_id] = deepcopy(payload)
            self.runs[request_id] = f"synthetic-run-{len(self.runs) + 1}"
        if self.throw_after_create:
            self.throw_after_create = False
            raise RuntimeError("synthetic connection lost after run creation")
        return self.runs[request_id]


class NoConfigReads(dict):
    def get(self, *args, **kwargs):
        pytest.fail("explicit/empty scope must not read pool")


def run(store, fetcher, submit, *, slot=SLOT, **kwargs):
    return run_slot(store, NoConfigReads(), slot, lambda: fetcher, submit, **kwargs)


def releases(store):
    return store.snapshot()["announcement_releases"]


def test_create_and_p_b_timeline_summary_precedes_fetch_and_occupies_quota(store):
    record = register(store)
    assert register(store) == record
    trace = []
    fetcher = FakeFetcher([official_title("P"), official_title("N")], trace)
    submit = IdempotentSubmit(trace=trace)
    first = run(store, fetcher, submit)
    assert first.fetch_call_count == 1 and fetcher.calls[0][0] == ["000958"]
    assert len(first.submitted_release_ids) == len(first.submitted_batch_ids) == 1
    assert len(submit.runs) == 1
    assert submit.calls[0][0]["kind"] == "immediate"
    assert [d["document_id"] for d in submit.calls[0][0]["documents"]] == [
        fixtures()["P"]["announcement_id"]
    ]
    run(store, fetcher, submit)
    assert len(submit.calls) == 1
    fetcher.items.append(official_title("B"))
    second = run(store, fetcher, submit, slot=SLOT.replace(hour=11, minute=0))
    assert any(d.status == "waiting" for d in second.decisions)
    assert len(submit.calls) == 1
    tomorrow = SLOT + timedelta(days=1)
    fetcher.items = [synthetic("new-today", tomorrow.date())]
    trace.clear()
    third = run(AnnouncementStore(store.path), fetcher, submit, slot=tomorrow)
    assert trace == ["submit:summary", "fetch"]
    assert len(third.submitted_release_ids) == 1 and len(submit.runs) == 2
    context = submit.calls[-1][0]
    assert [d["document_id"] for d in context["documents"]] == [
        fixtures()["B"]["announcement_id"]
    ]
    assert context["matched_alias_ids"] == ["asset_injection.share_purchase"]
    assert any(
        h["code"] == "unlock_follow_up" for h in context["documents"][0]["stage_hints"]
    )
    assert context["documents"][0]["url"] == fixtures()["B"]["source_url"]
    assert context["matched_symbols"] == ["000958"] and context["matched_keywords"]
    assert context["rule_label"] == "资产注入观察" and context["release_id"]
    assert context["batch_id"] and context["stage_hints"]
    assert all(d.status == "waiting" for d in third.decisions)
    assert third.submitted_batch_ids != first.submitted_batch_ids
    json.dumps(third.to_dict(), allow_nan=False)


def test_two_waiting_batches_merge_into_one_release_and_one_callback(store):
    record = register(store)
    submit, fetcher = IdempotentSubmit(), FakeFetcher([official_title("P")])
    run(store, fetcher, submit)
    fetcher.items = [official_title("B")]
    run(store, fetcher, submit, slot=SLOT.replace(hour=11, minute=0))
    fetcher.items = [synthetic("third")]
    run(store, fetcher, submit, slot=SLOT.replace(hour=13, minute=30))
    waiting = store.pending_batches(eligibility="eligible")
    assert len(waiting) == 2
    fetcher.items = []
    result = run(store, fetcher, submit, slot=SLOT + timedelta(days=1))
    assert len(result.submitted_release_ids) == 1
    released = store.get_release(result.submitted_release_ids[0])
    assert json.loads(released["member_batch_ids_json"]) == sorted(
        b["batch_id"] for b in waiting
    )
    assert len(json.loads(released["payload_json"])["documents"]) == 2
    assert len(submit.calls) == 2  # original P plus one combined summary
    assert len(store.load_state(record.rule_key)["quotas"]) == 2
    assert not store.pending_batches()


@pytest.mark.parametrize("lost_ack", [False, True])
def test_summary_only_skips_collection_admission_and_preserves_retry(
    store, monkeypatch, lost_ack
):
    register(store)
    fetcher = FakeFetcher([official_title("P")])
    submit = IdempotentSubmit()
    run(store, fetcher, submit)
    fetcher.items = [official_title("B")]
    run(store, fetcher, submit, slot=SLOT.replace(hour=11, minute=0))
    assert len(store.pending_batches()) == 1
    submit.throw_after_create = lost_ack

    def forbidden(*args, **kwargs):
        pytest.fail("collect=False must bypass factory, collect and admit")

    monkeypatch.setattr(
        "src.triggers.announcement_service.collect_with_fetcher", forbidden
    )
    monkeypatch.setattr(
        "src.triggers.announcement_service.admit_announcements", forbidden
    )

    # Use a weekday collection slot: the switch must work independently of the
    # planner's weekend/non-slot filtering.
    def summary_only():
        return run_slot(
            store,
            NoConfigReads(),
            SLOT + timedelta(days=1),
            forbidden,
            submit,
            collect=False,
        )

    result = summary_only()
    assert result.fetch_call_count == 0
    assert result.documents == result.matches == result.decisions == ()
    assert len(result.release_ids) == 1
    if lost_ack:
        assert not result.submitted_release_ids
        assert any(d.code == "release_submit_failed" for d in result.diagnostics)
        assert store.get_release(result.release_ids[0])["status"] == "frozen"
        retried = summary_only()
        assert retried.submitted_release_ids == result.release_ids
        assert submit.calls[-1] == submit.calls[-2]
    else:
        assert result.submitted_release_ids == result.release_ids
    assert len(submit.runs) == 2  # original P plus one summary, including retries
    calls = len(submit.calls)
    assert not summary_only().submitted_release_ids
    assert len(submit.calls) == calls


def test_summary_only_without_due_work_is_empty(store, monkeypatch):
    register(store)

    def forbidden(*args, **kwargs):
        pytest.fail("empty summary must not collect, admit, construct or submit")

    monkeypatch.setattr(
        "src.triggers.announcement_service.collect_with_fetcher", forbidden
    )
    monkeypatch.setattr(
        "src.triggers.announcement_service.admit_announcements", forbidden
    )
    result = run_slot(store, NoConfigReads(), SLOT, forbidden, forbidden, collect=False)
    assert result.fetch_call_count == 0
    assert result.documents == result.matches == result.decisions == ()
    assert result.release_ids == result.submitted_release_ids == ()
    assert not result.diagnostics


def test_three_same_round_immediates_and_independent_routes(store):
    template = sample_rule(
        topics=["asset_injection"],
        keywords=[],
        synonyms_version=VERSION,
        actions=[{"kind": "daily"}, {"kind": "brief"}],
    )
    record = register(store, template)
    fetcher = FakeFetcher(
        [official_title("P"), official_title("B"), synthetic("third")]
    )
    submit = IdempotentSubmit()
    result = run(store, fetcher, submit)
    assert len(result.submitted_release_ids) == len(submit.calls) == 2
    assert len({payload["route_key"] for payload, _ in submit.calls}) == 2
    assert all(len(payload["documents"]) == 3 for payload, _ in submit.calls)
    assert len(store.load_state(record.rule_key)["quotas"]) == 2
    assert all(
        json.loads(r["member_batch_ids_json"]) == [] and r["immediate_batch_id"]
        for r in releases(store)
    )


@pytest.mark.parametrize("paused", [False, True])
def test_no_active_rules_zero_fetch_release_submit_and_clock(store, paused):
    if paused:
        register(store)
        store.pause("owner", 1, at=SLOT)

    def forbidden(*args):
        pytest.fail("no active rule must not invoke a factory/callback/clock")

    result = run_slot(
        store, NoConfigReads(), SLOT, forbidden, forbidden, clock=forbidden
    )
    assert (
        result.fetch_call_count == 0
        and not result.active_rules
        and not result.release_ids
    )
    assert not releases(store)


@pytest.mark.parametrize("invalid", [None, "", " ", 5])
def test_empty_run_id_keeps_frozen_release_for_later_retry(store, invalid):
    register(store)
    fetcher = FakeFetcher([official_title("P")])
    first = run(store, fetcher, lambda payload, id: invalid)
    assert not first.submitted_release_ids
    assert any(d.code == "release_submit_failed" for d in first.diagnostics)
    sealed = releases(store)[0]
    assert sealed["status"] == "frozen" and sealed["run_id"] is None
    assert store.pending_batches()[0]["submitted_run_id"] is None
    submit = IdempotentSubmit()
    run(AnnouncementStore(store.path), fetcher, submit)
    saved = releases(store)[0]
    assert (
        saved["release_id"] == sealed["release_id"]
        and saved["request_id"] == sealed["request_id"]
    )
    assert (
        saved["payload_json"] == sealed["payload_json"]
        and saved["status"] == "submitted"
    )


def test_callback_creates_run_then_raises_retries_same_persisted_request(store):
    register(store)
    fetcher, submit = (
        FakeFetcher([official_title("P")]),
        IdempotentSubmit(throw_after_create=True),
    )
    first = run(store, fetcher, submit)
    assert not first.submitted_release_ids and len(submit.runs) == 1
    sealed = deepcopy(releases(store)[0])
    # A cosmetic update cannot change the already-frozen callback payload.
    store.update("owner", 1, expected_revision=1, label="new display label", at=SLOT)
    second = run(AnnouncementStore(store.path), fetcher, submit)
    assert second.submitted_release_ids == (sealed["release_id"],)
    assert len(submit.runs) == 1 and len(submit.calls) == 2
    assert submit.calls[0] == submit.calls[1]
    assert len(releases(store)) == 1


@pytest.mark.parametrize("after_commit", [False, True])
def test_callback_success_then_mark_failure_does_not_create_second_run(
    store, monkeypatch, after_commit
):
    register(store)
    fetcher, submit = FakeFetcher([official_title("P")]), IdempotentSubmit()
    original = store.mark_release_submitted

    def failure(*args):
        if after_commit:
            original(*args)
        raise RuntimeError("synthetic mark boundary crash")

    monkeypatch.setattr(store, "mark_release_submitted", failure)
    first = run(store, fetcher, submit)
    assert any(d.code == "release_mark_failed" for d in first.diagnostics)
    monkeypatch.setattr(store, "mark_release_submitted", original)
    run(AnnouncementStore(store.path), fetcher, submit)
    assert len(submit.runs) == len(releases(store)) == 1
    assert len(submit.calls) == (1 if after_commit else 2)
    assert releases(store)[0]["status"] == "submitted"


def waiting_setup(store):
    record = create(store)
    persist(store, record, ids=("first",))
    persist(store, record, ids=("second",), slot=SLOT.replace(hour=11, minute=0))
    persist(store, record, ids=("third",), slot=SLOT.replace(hour=13, minute=30))
    rows = [b for b in store.pending_batches() if b["status"] == "waiting"]
    payload = build_report_payload(rows, record)
    return record, rows, payload


def test_quota_already_taken_defers_without_split_or_due_rewrite(store):
    record, rows, payload = waiting_setup(store)
    tomorrow = SLOT + timedelta(days=1)
    persist(store, record, ids=("new-day",), slot=tomorrow.replace(hour=8))
    before = store.snapshot()
    result = store.freeze_release(
        record.rule_key, rows[0]["route_key"], tomorrow, payload, payload_hash(payload)
    )
    assert result["status"] == "deferred"
    assert store.snapshot() == before
    next_day = store.freeze_release(
        record.rule_key,
        rows[0]["route_key"],
        tomorrow + timedelta(days=1),
        payload,
        payload_hash(payload),
    )
    assert len(json.loads(next_day["release"]["member_batch_ids_json"])) == 2


def test_freeze_is_atomic_idempotent_and_checks_payload_hash_members(store):
    record, rows, payload = waiting_setup(store)
    day = SLOT + timedelta(days=1)
    before = store.snapshot()
    with pytest.raises(ValueError, match="release_payload_hash_mismatch"):
        store.freeze_release(
            record.rule_key, rows[0]["route_key"], day, payload, "wrong"
        )
    assert store.snapshot() == before
    with sqlite3.connect(store.path) as db:
        db.execute("""CREATE TRIGGER test_release_abort BEFORE UPDATE OF release_id ON announcement_batches
                      BEGIN SELECT RAISE(ABORT,'synthetic release failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic release failure"):
        store.freeze_release(
            record.rule_key, rows[0]["route_key"], day, payload, payload_hash(payload)
        )
    assert store.snapshot() == before
    with sqlite3.connect(store.path) as db:
        db.execute("DROP TRIGGER test_release_abort")
    first = store.freeze_release(
        record.rule_key, rows[0]["route_key"], day, payload, payload_hash(payload)
    )
    again = store.freeze_release(
        record.rule_key, rows[0]["route_key"], day, payload, payload_hash(payload)
    )
    assert again["release"] == first["release"] and len(releases(store)) == 1
    # New due evidence arriving after freezing cannot join its immutable payload.
    persist(store, record, ids=("fourth",), slot=SLOT.replace(hour=19, minute=0))
    new_rows = [
        b
        for b in store.pending_batches()
        if b["status"] == "waiting" and b["release_id"] is None
    ]
    new_payload = build_report_payload(new_rows, record)
    assert (
        store.freeze_release(
            record.rule_key,
            rows[0]["route_key"],
            day,
            new_payload,
            payload_hash(new_payload),
        )["status"]
        == "deferred"
    )
    assert (
        store.get_release(first["release"]["release_id"])["payload_json"]
        == first["release"]["payload_json"]
    )


def test_freeze_rejects_stale_member_snapshot(store):
    record, rows, payload = waiting_setup(store)
    persist(store, record, ids=("fourth",), slot=SLOT.replace(hour=19, minute=0))
    before = store.snapshot()
    with pytest.raises(AnnouncementConflict, match="release_members_changed"):
        store.freeze_release(
            record.rule_key,
            rows[0]["route_key"],
            SLOT + timedelta(days=1),
            payload,
            payload_hash(payload),
        )
    assert store.snapshot() == before


def test_concurrent_freeze_one_release_one_quota(store):
    record, rows, payload = waiting_setup(store)
    barrier = Barrier(2)

    def worker(_):
        barrier.wait(timeout=10)
        return store.freeze_release(
            record.rule_key,
            rows[0]["route_key"],
            SLOT + timedelta(days=1),
            payload,
            payload_hash(payload),
        )["release"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(worker, range(2))
    assert a == b and len(releases(store)) == 1
    assert len(store.load_state(record.rule_key)["quotas"]) == 2


def test_paused_release_not_retried_then_delete_cancels_and_preserves_payload(store):
    register(store)
    fetcher, submit = (
        FakeFetcher([official_title("P")]),
        IdempotentSubmit(throw_after_create=True),
    )
    run(store, fetcher, submit)
    original = releases(store)[0]
    store.pause("owner", 1, at=SLOT)
    paused = run(store, fetcher, submit)
    assert (
        not paused.release_ids
        and paused.fetch_call_count == 0
        and len(submit.calls) == 1
    )
    assert store.get_release(original["release_id"])["eligibility"] == "paused_review"
    store.delete("owner", 1, at=SLOT)
    deleted = store.get_release(original["release_id"])
    assert deleted["eligibility"] == "cancelled" and not store.due_releases(SLOT)
    assert deleted["payload_json"] == original["payload_json"]


@pytest.mark.parametrize(
    "policy,submits", [("send_accepted", 2), ("discard_accepted", 1)]
)
def test_resume_release_policy_and_reopen(store, policy, submits):
    register(store)
    fetcher, submit = (
        FakeFetcher([official_title("P")]),
        IdempotentSubmit(throw_after_create=True),
    )
    run(store, fetcher, submit)
    original = releases(store)[0]
    store.pause("owner", 1, at=SLOT)
    store.resume("owner", 1, pending_policy=policy, at=SLOT)
    run(AnnouncementStore(store.path), fetcher, submit)
    assert len(submit.calls) == submits and len(submit.runs) == 1
    assert releases(store)[0]["payload_json"] == original["payload_json"]


def test_release_submission_receipt_idempotence_and_unknown_not_retried(store):
    record, rows, payload = waiting_setup(store)
    day = SLOT + timedelta(days=1)
    release = store.freeze_release(
        record.rule_key, rows[0]["route_key"], day, payload, payload_hash(payload)
    )["release"]
    with pytest.raises(AnnouncementConflict, match="batch_submission_requires_release"):
        store.mark_batch_submitted(rows[0]["batch_id"], "run", day)
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE announcement_releases SET status='unknown'")
    assert not store.due_releases(day)
    with pytest.raises(AnnouncementConflict, match="release_not_frozen"):
        store.mark_release_submitted(release["release_id"], "run", day)
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE announcement_releases SET status='frozen'")
    first = store.mark_release_submitted(release["release_id"], "run", day)
    assert (
        store.mark_release_submitted(
            release["release_id"], "run", day + timedelta(days=1)
        )
        == first
    )
    with pytest.raises(
        AnnouncementConflict, match="release_already_submitted_to_other_run"
    ):
        store.mark_release_submitted(release["release_id"], "other", day)
    assert all(
        b["submitted_run_id"] == "run"
        for b in store.snapshot()["announcement_batches"]
        if b["release_id"]
    )


def test_payload_purity_and_frozen_history_fields(store):
    record, rows, payload = waiting_setup(store)
    before = deepcopy(rows)
    assert build_report_payload(list(reversed(rows)), record) == payload
    assert rows == before
    json.dumps(payload, allow_nan=False)
    assert payload["kind"] == "summary" and payload["delay_reasons"]
    assert all(
        d["time_precision"] == "date"
        and d["published_at"] is None
        and d["categories"] == []
        for d in payload["documents"]
    )


def test_inflight_pause_blocks_admission_and_release(store):
    register(store)
    fetcher = FakeFetcher([official_title("P")])
    original = fetcher.fetch_announcements_status

    def fetch(*args, **kwargs):
        store.pause("owner", 1, at=SLOT)
        return original(*args, **kwargs)

    fetcher.fetch_announcements_status = fetch
    submit = IdempotentSubmit()
    result = run(store, fetcher, submit)
    assert not result.submitted_release_ids and not releases(store)
    assert any(d.code == "admission_apply_failed" for d in result.diagnostics)


def test_weekend_0950_releases_summary_without_constructing_fetcher(store):
    register(store)
    submit, fetcher = IdempotentSubmit(), FakeFetcher([official_title("P")])
    run(store, fetcher, submit)
    fetcher.items = [official_title("B", (SLOT + timedelta(days=1)).date())]
    # Friday first batch then Friday second batch => Saturday summary.
    friday = SLOT + timedelta(days=1)
    run(store, fetcher, submit, slot=friday)
    fetcher.items = [synthetic("friday-second", friday.date())]
    run(store, fetcher, submit, slot=friday.replace(hour=11, minute=0))

    def forbidden():
        pytest.fail("Saturday 09:50 must not construct an announcement fetcher")

    before = len(submit.calls)
    result = run_slot(
        store, NoConfigReads(), friday + timedelta(days=1), forbidden, submit
    )
    assert result.fetch_call_count == 0 and len(submit.calls) == before + 1
    assert submit.calls[-1][0]["kind"] == "summary"


def test_admission_committed_before_immediate_freeze_recovers_off_slot(store):
    record = create(store)
    persist(store, record)
    assert not releases(store)

    def forbidden():
        pytest.fail("off-slot recovery must not fetch")

    submit = IdempotentSubmit()
    result = run_slot(
        AnnouncementStore(store.path),
        NoConfigReads(),
        SLOT.replace(hour=10, minute=15),
        forbidden,
        submit,
    )
    assert result.fetch_call_count == 0 and len(result.submitted_release_ids) == 1
    assert len(store.load_state(record.rule_key)["quotas"]) == 1


def test_additive_release_migration_preserves_existing_s3b_batches(store):
    record, rows, payload = waiting_setup(store)
    before_state = store.load_state(record.rule_key)
    with sqlite3.connect(store.path) as db:
        # Reconstruct the previous S3b schema in this disposable DB only.
        db.execute("ALTER TABLE announcement_batches DROP COLUMN release_id")
        db.execute("DROP TABLE announcement_releases")
    reopened = AnnouncementStore(store.path)
    assert reopened.load_state(record.rule_key) == before_state
    frozen = reopened.freeze_release(
        record.rule_key,
        rows[0]["route_key"],
        SLOT + timedelta(days=1),
        payload,
        payload_hash(payload),
    )
    assert frozen["status"] == "frozen"
    assert len(reopened.snapshot()["announcement_batches"]) == 3


def test_payload_must_match_persisted_members_not_just_have_valid_hash(store):
    record, rows, payload = waiting_setup(store)
    payload["documents"][0]["title"] = "forged title"
    before = store.snapshot()
    with pytest.raises(AnnouncementConflict, match="release_payload_or_rule_changed"):
        store.freeze_release(
            record.rule_key,
            rows[0]["route_key"],
            SLOT + timedelta(days=1),
            payload,
            payload_hash(payload),
        )
    assert store.snapshot() == before


def test_callback_pause_race_records_actual_run_receipt_without_new_collection(store):
    register(store)
    fetcher, submit = FakeFetcher([official_title("P")]), IdempotentSubmit()

    def callback(payload, request_id):
        run_id = submit(payload, request_id)
        store.pause("owner", 1, at=SLOT)
        return run_id

    result = run(store, fetcher, callback)
    assert len(result.submitted_release_ids) == 1
    saved = releases(store)[0]
    assert saved["status"] == "submitted" and saved["eligibility"] == "paused_review"
    # Pausing cannot erase a run already created by the injected boundary.
    assert saved["run_id"] == next(iter(submit.runs.values()))
    second = run(store, fetcher, callback)
    assert (
        not second.release_ids
        and second.fetch_call_count == 0
        and len(submit.calls) == 1
    )
