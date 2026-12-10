"""S4b: real report queue API/SQLite, fake host and sources; never run workers.

P/N/B titles are official fixtures; replay dates and confirmed identities are
synthetic. The executor ledger is real to exercise request-id input conflicts.
"""

import smtplib
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace

import pytest
import requests

from src.core.execution import ExecutionStore
from src.triggers.announcement_runtime import (
    JOB_ID,
    MODULE_ID,
    TIMER_KEY,
    AnnouncementRuntime,
    announcement_slot,
    next_announcement_slot,
)
from src.triggers.announcement_store import AnnouncementStore
from src.triggers.announcement_submit import make_submit_callback
from tests.triggers.test_announcement_admission import SLOT
from tests.triggers.test_announcement_admission import rule as sample_rule
from tests.triggers.test_announcement_service import (
    FakeFetcher,
    NoConfigReads,
    official_title,
    register,
    releases,
)


@pytest.fixture(autouse=True)
def no_external_effects(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("S4b must not fetch, render reports or send notifications")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(smtplib, "SMTP", forbidden)
    monkeypatch.setattr(smtplib, "SMTP_SSL", forbidden)
    from src.core import report_execution
    from src.data.announcement_fetcher import AnnouncementFetcher

    monkeypatch.setattr(report_execution, "_report_handler", forbidden)
    monkeypatch.setattr(AnnouncementFetcher, "__init__", forbidden)


class FakeExecution:
    """Never starts threads; manually execute only the announcement JobSpec."""

    def __init__(self, path):
        self.store = ExecutionStore(path)
        self.running = True
        self.modules, self.callbacks, self.timers = {}, {}, {}
        self.calls = []
        self.throw_after_create = False
        self.dict_result = False

    def is_registered(self, name):
        return name in self.modules

    def module_status(self, name):
        return self.store.module_status(name)

    def register(self, module):
        self.modules[module.id] = module
        self.store.apply(module, preserve_enabled=True)

    def apply(self, module):
        self.modules[module.id] = module
        self.store.apply(module, preserve_enabled=False)

    def bind_lifecycle(self, name, callback):
        self.callbacks[name] = callback

    def enable(self, name):
        self.store.set_enabled(name, True)
        self.callbacks[name](True)

    def disable(self, name):
        self.store.set_enabled(name, False)
        self.callbacks[name](False)

    def add_timer(self, key, deadline, callback, *, module_id):
        self.timers[key] = (deadline, callback, module_id)

    def cancel_timer(self, key):
        self.timers.pop(key, None)

    def submit(self, job_id, payload, **kwargs):
        self.calls.append((job_id, deepcopy(payload), kwargs))
        run_id = self.store.submit(job_id, payload, **kwargs)
        if self.throw_after_create and job_id.startswith("reports."):
            self.throw_after_create = False
            raise RuntimeError("synthetic lost acknowledgement after run creation")
        return {"id": run_id} if self.dict_result else run_id

    def report_runs(self):
        return [r for r in self.store.list_runs() if r["job_id"].startswith("reports.")]


@pytest.fixture
def setup(tmp_path):
    execution = FakeExecution(tmp_path / "execution.sqlite")
    clock = SimpleNamespace(now=SLOT)
    fetcher = FakeFetcher([official_title("P"), official_title("N")])
    constructions = []

    def factory():
        constructions.append(True)
        return fetcher

    runtime = AnnouncementRuntime(
        {},
        execution,
        store_path=tmp_path / "announcements.sqlite",
        config_path=tmp_path / "config.yaml",
        clock=lambda: clock.now,
        fetcher_factory=factory,
    )
    runtime.start()
    return SimpleNamespace(
        runtime=runtime,
        execution=execution,
        clock=clock,
        fetcher=fetcher,
        constructions=constructions,
    )


def execute(s, at=None):
    if at is not None:
        s.clock.now = at
    job = s.execution.modules[MODULE_ID].jobs[0]
    return job.handler(
        {"slot_at": s.clock.now.isoformat()},
        SimpleNamespace(cancel_event=Event()),
    )


@pytest.mark.parametrize(
    "day,times",
    [
        ("2026-12-11", ["09:50", "11:00", "13:30", "14:30", "19:00"]),
        ("2026-12-12", ["09:50", "10:00", "14:00", "19:00"]),
        ("2026-12-13", ["09:50", "10:00", "14:00", "19:00"]),
    ],
)
def test_slot_minutes_boundaries_timezone_and_next(day, times):
    midnight = datetime.fromisoformat(day + "T00:00:00+08:00")
    found = []
    for minute in range(24 * 60):
        at = midnight + timedelta(minutes=minute)
        if announcement_slot(at):
            found.append(at.strftime("%H:%M"))
            assert announcement_slot(at + timedelta(seconds=59)) == at
            assert announcement_slot(at.astimezone(timezone.utc)) == at
            assert next_announcement_slot(at - timedelta(microseconds=1)) == at
    assert found == times
    assert (
        next_announcement_slot(midnight.replace(hour=20)).date()
        == (midnight + timedelta(days=1)).date()
    )


def test_naive_slots_and_implicit_store_rejected(tmp_path):
    with pytest.raises(ValueError, match="aware"):
        announcement_slot(SLOT.replace(tzinfo=None))
    execution = FakeExecution(tmp_path / "exec.sqlite")
    with pytest.raises(TypeError):
        AnnouncementRuntime({}, execution, config_path=tmp_path / "c.yaml")
    with pytest.raises(ValueError, match="explicit"):
        AnnouncementRuntime({}, execution, store_path="", config_path="c.yaml")


def test_empty_paused_and_non_slot_never_construct_or_submit(setup):
    s = setup
    s.runtime.config = NoConfigReads()
    assert execute(s).status == "succeeded"
    register(s.runtime.store)
    s.runtime.store.pause("owner", 1, at=SLOT)
    assert execute(s).status == "succeeded"
    assert execute(s, SLOT.replace(hour=12)).reason == "not_announcement_slot"
    assert s.constructions == s.execution.calls == []


def test_official_p_b_timeline_real_report_submit_and_restart(setup):
    s = setup
    register(s.runtime.store)
    assert execute(s).status == "succeeded"
    first = s.execution.report_runs()[0]
    release = releases(s.runtime.store)[0]
    assert first["request_id"] == release["request_id"]
    assert first["source"] == "announcement_trigger"
    payload = first["payload"]
    assert payload["kind"] == "daily" and payload["force"] is True
    assert payload["report_id"] == "morning_snapshot"
    context = payload["config_snapshot"]["_announcement_context"]
    assert context["release_id"] == release["release_id"]
    assert context["matched_alias_ids"] and context["documents"][0]["url"]
    assert "_trigger_context" not in payload["config_snapshot"]
    assert s.fetcher.calls[0][0] == ["000958"]
    assert execute(s).status == "succeeded"
    assert len(s.execution.report_runs()) == 1
    s.fetcher.items.append(official_title("B"))
    assert execute(s, SLOT.replace(hour=11, minute=0)).status == "succeeded"
    assert len(s.execution.report_runs()) == 1
    assert len(s.runtime.store.pending_batches()) == 1
    # Re-open announcement store; executor ledger survives independently.
    s.runtime.store = AnnouncementStore(s.runtime.store.path)
    assert execute(s, SLOT + timedelta(days=1)).status == "succeeded"
    runs = s.execution.report_runs()
    assert len(runs) == 2
    summary = next(
        r["payload"]["config_snapshot"]["_announcement_context"]
        for r in runs
        if r["payload"]["config_snapshot"]["_announcement_context"]["kind"] == "summary"
    )
    assert len(summary["documents"]) == 1
    assert summary["stage_hints"]
    assert summary["documents"][0]["title"] == official_title("B")["title"]


def test_lost_ack_retries_same_request_payload_and_run(setup):
    s = setup
    register(s.runtime.store)
    s.execution.throw_after_create = True
    assert execute(s).status == "failed"
    old = releases(s.runtime.store)[0]
    assert old["status"] == "frozen" and s.runtime.last_error
    s.runtime.store = AnnouncementStore(s.runtime.store.path)
    assert execute(s, SLOT.replace(hour=11, minute=0)).status == "succeeded"
    new = releases(s.runtime.store)[0]
    assert new["release_id"] == old["release_id"]
    assert new["request_id"] == old["request_id"]
    assert new["status"] == "submitted"
    calls = [c for c in s.execution.calls if c[0].startswith("reports.")]
    assert len(calls) == 2 and calls[0] == calls[1]
    assert len(s.execution.report_runs()) == 1
    assert new["run_id"] == s.execution.report_runs()[0]["id"]


def test_timer_only_enqueues_job_registration_busy_stop_and_isolation(setup):
    s = setup
    job = s.execution.modules[MODULE_ID].jobs[0]
    assert job.id == JOB_ID and job.lane == "announcement_sources"
    assert job.concurrency_key == JOB_ID
    _, timer, module = s.execution.timers[TIMER_KEY]
    assert module == MODULE_ID
    timer()
    assert s.constructions == [] and s.runtime.last_summary is None
    assert len(s.execution.calls) == 1
    timer()
    assert len(s.execution.calls) == 1  # queued job still owns this lane
    assert s.runtime.diagnostics[0]["code"] == "announcement_job_busy"
    result = job.handler({"slot_at": "invalid"}, SimpleNamespace(cancel_event=Event()))
    assert result.status == "failed" and s.runtime.last_error
    assert s.execution.running
    s.runtime.stop()
    assert TIMER_KEY not in s.execution.timers and s.execution.running
    timer()  # already dispatched callbacks are harmless after stop
    assert len(s.execution.calls) == 1
    assert execute(s).reason == "announcement_job_stopped"


def test_missed_timer_and_stale_job_do_not_backfill(setup):
    s = setup
    timer = s.execution.timers[TIMER_KEY][1]
    s.clock.now = SLOT + timedelta(minutes=2)
    timer()
    assert s.execution.calls == []
    assert s.runtime.diagnostics[0]["code"] == "announcement_slot_missed"
    s.clock.now = SLOT + timedelta(minutes=7)
    job = s.execution.modules[MODULE_ID].jobs[0]
    result = job.handler(
        {"slot_at": SLOT.isoformat()}, SimpleNamespace(cancel_event=Event())
    )
    assert result.reason == "announcement_slot_stale"


def test_weekend_a_only_and_0950_summary_without_collection(setup, monkeypatch):
    s = setup
    register(s.runtime.store)
    register(s.runtime.store, template=sample_rule(symbol="AAPL"), number=2)
    saturday = SLOT + timedelta(days=2)

    def forbidden(*args, **kwargs):
        pytest.fail("weekend summary must not call collect or admit")

    with monkeypatch.context() as patch:
        patch.setattr(
            "src.triggers.announcement_service.collect_with_fetcher", forbidden
        )
        patch.setattr(
            "src.triggers.announcement_service.admit_announcements", forbidden
        )
        assert execute(s, saturday).status == "succeeded"
    assert s.constructions == []  # natural-day summary boundary, not A collection
    assert s.execution.report_runs() == []
    assert s.runtime.last_summary.documents == ()
    s.fetcher.items = [official_title("P", saturday.date())]
    assert execute(s, saturday.replace(hour=10, minute=0)).status == "succeeded"
    assert len(s.constructions) == 1
    assert [call[0] for call in s.fetcher.calls] == [["000958"]]
    assert len(s.execution.report_runs()) == 1
    assert s.runtime.last_summary.decisions[0].status == "immediate"


def release_payload(kind="daily"):
    return {
        "request_id": "release-request",
        "release_id": "release-id",
        "batch_ids": ["batch-id"],
        "kind": "summary",
        "action": {"kind": kind, "payload": {}},
        "documents": [],
    }


@pytest.mark.parametrize("kind", ["daily", "brief"])
@pytest.mark.parametrize("dict_result", [False, True])
def test_adapter_kind_results_idempotency_and_config_isolation(
    tmp_path, kind, dict_result
):
    runtime = FakeExecution(tmp_path / "exec.sqlite")
    runtime.dict_result = dict_result
    config = {"report": {"enabled": True}}
    callback = make_submit_callback(config, runtime, tmp_path / "config.yaml")
    payload = release_payload(kind)
    payload["action"]["payload"]["report_id"] = "afternoon_snapshot"
    run_id = callback(payload, "release-request")
    config["report"]["enabled"] = False
    assert callback(payload, "release-request") == run_id
    assert len(runtime.report_runs()) == 1
    queued = runtime.report_runs()[0]["payload"]
    assert queued["kind"] == kind
    assert queued["report_id"] == "afternoon_snapshot"
    assert queued["config_snapshot"]["report"]["enabled"] is True
    assert "_announcement_context" not in config


@pytest.mark.parametrize("value", [None, "", {}, {"id": ""}, {"id": 42}])
def test_adapter_empty_submit_response_raises(tmp_path, monkeypatch, value):
    monkeypatch.setattr(
        "src.triggers.announcement_submit.submit_report", lambda *a, **k: value
    )
    callback = make_submit_callback({}, object(), tmp_path / "c.yaml")
    with pytest.raises(ValueError, match="run_id"):
        callback(release_payload(), "release-request")


@pytest.mark.parametrize(
    "mutation",
    [
        {"request_id": "different"},
        {"release_id": ""},
        {"batch_ids": []},
        {"action": {"kind": "optimize"}},
        {"action": {"kind": "daily", "payload": []}},
        {"action": {"kind": "daily", "payload": {"report_id": ""}}},
    ],
)
def test_adapter_rejects_bad_evidence_or_action(tmp_path, mutation):
    callback = make_submit_callback({}, object(), tmp_path / "c.yaml")
    with pytest.raises((ValueError, TypeError)):
        callback({**release_payload(), **mutation}, "release-request")


def test_adapter_refuses_legacy_authorization_context(tmp_path):
    with pytest.raises(ValueError, match="legacy trigger context"):
        make_submit_callback({"_trigger_context": {}}, object(), tmp_path / "c.yaml")


def test_adapter_requires_explicit_runtime_and_config_path(tmp_path):
    with pytest.raises(ValueError, match="explicit report runtime"):
        make_submit_callback({}, None, tmp_path / "c.yaml")
    with pytest.raises(ValueError, match="explicit config_path"):
        make_submit_callback({}, object(), "")


@pytest.mark.parametrize("failure", ["before", "empty"])
def test_failed_submit_is_frozen_and_retryable(setup, monkeypatch, failure):
    s = setup
    register(s.runtime.store)
    original = s.execution.submit

    def broken(*args, **kwargs):
        if failure == "before":
            raise RuntimeError("synthetic failure before submission")
        return ""

    monkeypatch.setattr(s.execution, "submit", broken)
    assert execute(s).status == "failed"
    old = releases(s.runtime.store)[0]
    assert old["status"] == "frozen" and not old["run_id"]
    assert s.execution.report_runs() == []
    monkeypatch.setattr(s.execution, "submit", original)
    assert execute(s, SLOT.replace(hour=11, minute=0)).status == "succeeded"
    assert releases(s.runtime.store)[0]["request_id"] == old["request_id"]
    assert len(s.execution.report_runs()) == 1


def test_stop_during_fetch_leaves_release_frozen_without_report_submit(setup):
    s = setup
    register(s.runtime.store)
    original = s.fetcher.fetch_announcements_status

    def fetch(*args, **kwargs):
        result = original(*args, **kwargs)
        s.runtime.stop()
        return result

    s.fetcher.fetch_announcements_status = fetch
    assert execute(s).status == "failed"
    assert s.execution.report_runs() == []
    assert releases(s.runtime.store)[0]["status"] == "frozen"
    assert s.execution.running


def test_timer_submit_error_isolated_and_rearmed(setup, monkeypatch):
    s = setup

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic queue failure")

    monkeypatch.setattr(s.execution, "submit", fail)
    s.execution.timers[TIMER_KEY][1]()
    assert "queue failure" in s.runtime.last_error
    assert s.execution.timers[TIMER_KEY][0] == SLOT.replace(hour=11, minute=0)
    assert s.execution.running


def test_weekend_summary_submits_accepted_b_but_never_fetches(setup, monkeypatch):
    s = setup
    register(s.runtime.store)
    friday = SLOT + timedelta(days=1)
    s.fetcher.items = [official_title("P", friday.date())]
    assert execute(s, friday).status == "succeeded"
    s.fetcher.items.append(official_title("B", friday.date()))
    assert execute(s, friday.replace(hour=11, minute=0)).status == "succeeded"
    calls = len(s.constructions)

    def forbidden(*args, **kwargs):
        pytest.fail("weekend summary must bypass collection/admission entirely")

    monkeypatch.setattr(
        "src.triggers.announcement_service.collect_with_fetcher", forbidden
    )
    monkeypatch.setattr(
        "src.triggers.announcement_service.admit_announcements", forbidden
    )
    assert execute(s, friday + timedelta(days=1)).status == "succeeded"
    assert len(s.constructions) == calls
    assert len(s.execution.report_runs()) == 2
    assert s.runtime.last_summary.fetch_call_count == 0
    assert len(s.runtime.last_summary.submitted_release_ids) == 1
    assert s.runtime.last_summary.documents == s.runtime.last_summary.decisions == ()
    assert execute(s).status == "succeeded"
    assert len(s.execution.report_runs()) == 2


@pytest.mark.parametrize("days", [0, 2, 3])
def test_runtime_passes_explicit_collection_policy_for_every_slot(
    setup, monkeypatch, days
):
    from src.triggers.announcement_service import run_slot

    s = setup
    calls = []

    def observed(*args, **kwargs):
        calls.append((kwargs["collect"], kwargs["markets"]))
        return run_slot(*args, **kwargs)

    monkeypatch.setattr("src.triggers.announcement_runtime.run_slot", observed)
    times = (
        [(9, 50), (11, 0), (13, 30), (14, 30), (19, 0)]
        if days == 0
        else [(9, 50), (10, 0), (14, 0), (19, 0)]
    )
    for hour, minute in times:
        at = (SLOT + timedelta(days=days)).replace(hour=hour, minute=minute)
        assert execute(s, at).status == "succeeded"
    expected = (
        [(True, None)] * 5
        if days == 0
        else [(False, ("A",)), (True, ("A",)), (True, ("A",)), (True, ("A",))]
    )
    assert calls == expected


def test_config_drift_retry_does_not_invent_another_request_or_run(tmp_path):
    runtime = FakeExecution(tmp_path / "exec.sqlite")
    path = tmp_path / "config.yaml"
    payload = release_payload()
    first = make_submit_callback({"report": {"style": "a"}}, runtime, path)
    first(payload, payload["request_id"])
    changed = make_submit_callback({"report": {"style": "b"}}, runtime, path)
    with pytest.raises(ValueError, match="different input"):
        changed(payload, payload["request_id"])
    assert len(runtime.report_runs()) == 1
