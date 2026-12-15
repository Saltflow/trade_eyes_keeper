"""Synthetic trigger receipts exercise the real shared queue without networks."""

import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from src.core import report_execution as reports
from src.core.execution import ExecutionRuntime, ExecutionStore, RunResult
from src.core.execution_health import HealthReporter
from src.notification.manager import NotifierManager
from src.triggers.delivery import TriggerChatNotifier, binding_status
from src.triggers.facts import FactSnapshot, FactValue
from src.triggers.runtime import TriggerRuntime
from src.triggers.self_check import describe_signals, inspect_signals
from src.triggers.source_health import DISCLOSURES, PAYMENT, source_checks

NOW = datetime(2026, 11, 2, 1, 50, tzinfo=timezone.utc)


@pytest.fixture
def profile(tmp_path):
    return {
        "storage": {"data_dir": str(tmp_path)},
        # Synthetic unit pool only; no report/HTML/business system is run.
        "stocks": ["601088", "00700", "VOO"],
        "interactive": {
            "feishu": {
                "enabled": True,
                "allowed_chat_ids": ["chat-a", "chat-b"],
                "app_id": "test-app",
                "app_secret": "test-secret",
            }
        },
        "notification": {"email": {"enabled": True}, "feishu": {"enabled": True}},
    }


def make_runtime(config, **kwargs):
    execution = ExecutionRuntime(ExecutionStore(reports.runtime_path(config)))
    path = execution.store.path.parent.parent / "trigger-test.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    trigger = TriggerRuntime(
        config, execution, clock=lambda: NOW, config_path=path, **kwargs
    )
    return trigger, execution


def dated(trigger, *, kinds=("daily",), key="date", owner="alice", chat="chat-a"):
    return trigger.store.create(
        owner,
        {
            "label": "逆回购到期",
            "schedule": {"at": NOW.isoformat()},
            "actions": [{"kind": kind, "payload": {"chat_id": chat}} for kind in kinds],
        },
        key,
        now=NOW - timedelta(days=1),
    )


def admit(trigger):
    trigger.evaluator.evaluate(None, now=NOW)
    trigger._submit_pending(trigger.config)
    return trigger.store.actions("alice")


def run_and_settle(trigger, execution, action):
    execution.start()
    try:
        result = RunResult.from_dict(
            execution.wait(action["run_id"], timeout=5)["result"]
        )
        trigger.reconcile()
        return result
    finally:
        execution.stop(drain=True)


def test_atomic_enqueue_failure_rolls_back_claim(profile, monkeypatch):
    trigger, execution = make_runtime(profile)
    dated(trigger)
    trigger.evaluator.evaluate(None, now=NOW)
    original = execution.store.submit
    monkeypatch.setattr(
        execution.store, "submit", Mock(side_effect=RuntimeError("synthetic crash"))
    )
    with pytest.raises(RuntimeError):
        trigger._submit_pending(profile)
    assert trigger.store.actions("alice")[0]["state"] == "pending"
    monkeypatch.setattr(execution.store, "submit", original)
    trigger._submit_pending(profile)
    assert trigger.store.actions("alice")[0]["state"] == "submitted"


def test_report_actions_reuse_report_lane_full_pool_and_private_route(
    profile, monkeypatch
):
    observed = []

    def report(payload, ctx):
        config = payload["config_snapshot"]
        assert binding_status(config, run_id=ctx.run_id) == "allowed"
        observed.append(payload)
        return RunResult(
            "succeeded", "mock_report", deliveries={"feishu": {"status": "sent"}}
        )

    monkeypatch.setattr(reports, "_report_handler", report)
    trigger, execution = make_runtime(profile)
    dated(trigger, kinds=("brief", "daily"))
    actions = admit(trigger)
    execution.start()
    try:
        for action in actions:
            assert execution.wait(action["run_id"], timeout=5)["status"] == "succeeded"
        trigger.reconcile()
    finally:
        execution.stop(drain=True)
    assert {p["kind"] for p in observed} == {"brief", "daily"}
    for payload in observed:
        cfg = payload["config_snapshot"]
        assert cfg["stocks"] == profile["stocks"]
        assert cfg["_trigger_context"]["chat_id"] == "chat-a"
        assert "test-secret" not in str(payload)
        assert payload["force"] is True
        assert "#1" in cfg["_trigger_context"]["reason"]
    assert all(a["state"] == "completed" for a in trigger.store.actions("alice"))


def test_trigger_notifiers_use_guarded_configured_channels(profile):
    from src.triggers.email_delivery import TriggerEmailNotifier
    from src.triggers.telegram_delivery import TriggerTelegramNotifier

    profile["notification"]["telegram"] = {"enabled": True}
    routed = {**profile, "_trigger_context": {"chat_id": "chat-a"}}
    notifier = NotifierManager(routed)
    assert isinstance(notifier.email, TriggerEmailNotifier)
    assert isinstance(notifier.telegram, TriggerTelegramNotifier)
    assert isinstance(notifier.feishu, TriggerChatNotifier)
    for guard in (
        notifier.email._delivery_guard,
        notifier.telegram._delivery_guard,
        notifier.feishu._guard,
    ):
        assert guard() == {"status": "failed", "reason": "trigger_binding_invalid"}


def test_forged_route_cannot_borrow_someone_elses_action(profile):
    trigger, execution = make_runtime(profile)
    dated(trigger)
    action = admit(trigger)[0]
    original = execution.store.get(action["run_id"])["payload"]["config_snapshot"][
        "_trigger_context"
    ]
    assert (
        binding_status(
            {**profile, "_trigger_context": {**original, "chat_id": "chat-b"}}
        )
        == "invalid"
    )
    assert (
        binding_status({**profile, "_trigger_context": {**original, "owner": "bob"}})
        == "invalid"
    )


def test_idle_timer_does_not_write_runs_and_future_date_has_no_provider_work(profile):
    trigger, execution = make_runtime(
        profile, fact_loader=Mock(side_effect=AssertionError("source queried"))
    )
    trigger.started = True
    trigger._timer()
    with execution.store.connection() as db:
        assert db.execute("SELECT count(*) FROM execution_runs").fetchone()[0] == 0
    trigger.store.create(
        "alice",
        {
            "label": "未来",
            "schedule": {"at": (NOW + timedelta(days=18)).isoformat()},
            "actions": [{"kind": "daily", "payload": {"chat_id": "chat-a"}}],
        },
        "future",
    )
    trigger._timer()
    with execution.store.connection() as db:
        assert db.execute("SELECT count(*) FROM execution_runs").fetchone()[0] == 0


def test_minimal_fact_dependencies_latest_price_edge_and_recovery(profile, monkeypatch):
    from src.triggers import snapshots

    monkeypatch.setattr(snapshots, "load_report_snapshot", lambda cfg: {})
    calls = []
    price = [51]

    def loader(dependencies, config, **kwargs):
        calls.append(set(dependencies))
        return FactSnapshot(
            NOW,
            NOW,
            facts={
                "quotes.601088.last": FactValue(
                    price[0],
                    "available",
                    NOW,
                    NOW,
                    "synthetic",
                    path="quotes.601088.last",
                )
            },
        )

    trigger, _execution = make_runtime(profile, fact_loader=loader)
    trigger.store.create(
        "alice",
        {
            "label": "跌破50",
            "condition": {"field": "quotes.601088.last", "op": "lt", "value": 50},
            "actions": [{"kind": "brief", "payload": {"chat_id": "chat-a"}}],
        },
        "price",
    )
    ctx = SimpleNamespace(cancel_event=SimpleNamespace(is_set=lambda: False))
    assert trigger._evaluate({}, ctx).status == "succeeded"
    assert trigger.store.actions("alice") == []
    price[0] = 49
    assert trigger._evaluate({}, ctx).status == "succeeded"
    assert trigger._evaluate({}, ctx).status == "succeeded"
    assert len(trigger.store.actions("alice")) == 1
    assert calls == [{"quotes.601088.last"}] * 3


def test_slow_free_indicator_is_not_overwritten_by_empty_fast_report_snapshot(
    profile, monkeypatch
):
    from src.triggers import snapshots

    monkeypatch.setattr(snapshots, "load_report_snapshot", lambda cfg: {})

    def loader(dependencies, config, **kwargs):
        snapshot = FactSnapshot(NOW, NOW)
        snapshot.facts["stocks_data.601088.ma60"] = FactValue(
            45 if "stocks_data.601088.ma60" in dependencies else None,
            "available" if "stocks_data.601088.ma60" in dependencies else "unknown",
            NOW,
            NOW,
        )
        if "quotes.601088.last" in dependencies:
            snapshot.facts["quotes.601088.last"] = FactValue(49, "available", NOW, NOW)
        return snapshot

    trigger, _execution = make_runtime(profile, fact_loader=loader)
    # A completed independent slow job publishes its source-bearing snapshot.
    trigger._slow_snapshot = loader({"stocks_data.601088.ma60"}, profile)
    trigger._slow_loaded_key = trigger._facts_key(
        {"stocks_data.601088.ma60"}, profile, {}
    )
    facts = trigger._load_facts(
        profile, {"stocks_data.601088.ma60", "quotes.601088.last"}
    )
    assert facts.resolve("stocks_data.601088.ma60").value == 45
    assert facts.resolve("stocks_data.601088.ma60").status == "available"


def test_due_clock_lane_delivers_while_market_collection_is_blocked(
    profile, monkeypatch
):
    from src.triggers import snapshots

    monkeypatch.setattr(snapshots, "load_report_snapshot", lambda cfg: {})
    collecting, release, sent = threading.Event(), threading.Event(), threading.Event()

    def loader(*args, **kwargs):
        collecting.set()
        assert release.wait(8), "test did not release its source stub"
        return FactSnapshot(NOW, NOW)

    def report(payload, ctx):
        sent.set()
        return RunResult("succeeded", "synthetic_report")

    monkeypatch.setattr(reports, "_report_handler", report)
    trigger, execution = make_runtime(profile, fact_loader=loader)
    trigger.store.create(
        "alice",
        {
            "label": "慢源",
            "condition": {"field": "quotes.601088.last", "op": "lt", "value": 50},
            "actions": [{"kind": "daily", "payload": {"chat_id": "chat-a"}}],
        },
        "slow",
    )
    execution.start()
    try:
        trigger.start()
        trigger._timer()  # Synthetic business clock is ahead of OS timer time.
        assert collecting.wait(3)
        dated(trigger)
        trigger.kick()
        trigger._timer()
        assert sent.wait(3), "clock/report was blocked by market facts"
        assert not release.is_set()
    finally:
        release.set()
        execution.stop(drain=True)


def test_slow_history_collection_does_not_block_fresh_quote_action(
    profile, monkeypatch
):
    from src.triggers import snapshots

    monkeypatch.setattr(snapshots, "load_report_snapshot", lambda cfg: {})
    collecting, release, sent = threading.Event(), threading.Event(), threading.Event()

    def loader(dependencies, config, **kwargs):
        if "stocks_data.601088.ma60" in dependencies:
            collecting.set()
            assert release.wait(8)
            return FactSnapshot(NOW, NOW)
        return FactSnapshot(
            NOW, NOW, facts={"quotes.601088.last": FactValue(49, "available", NOW, NOW)}
        )

    def report(payload, ctx):
        sent.set()
        return RunResult("succeeded", "synthetic_report")

    monkeypatch.setattr(reports, "_report_handler", report)
    trigger, execution = make_runtime(profile, fact_loader=loader)
    for key, field in (
        ("slow", "stocks_data.601088.ma60"),
        ("fast", "quotes.601088.last"),
    ):
        trigger.store.create(
            "alice",
            {
                "label": key,
                "condition": {"field": field, "op": "lt", "value": 50},
                "actions": [{"kind": "daily", "payload": {"chat_id": "chat-a"}}],
            },
            key,
        )
    execution.start()
    try:
        trigger.start()
        trigger._timer()
        assert collecting.wait(3)
        assert sent.wait(3), "latest-price trigger waited for slow historical source"
        assert not release.is_set()
    finally:
        release.set()
        execution.stop(drain=True)


def test_disabled_report_module_leaves_actions_pending(profile):
    trigger, execution = make_runtime(profile)
    dated(trigger, kinds=("brief", "daily"))
    reports.register_report_jobs(execution, config=profile)
    execution.disable("reports")
    actions = admit(trigger)
    assert [action["state"] for action in actions] == ["pending", "pending"]
    with execution.store.connection() as db:
        assert db.execute("SELECT count(*) FROM execution_runs").fetchone()[0] == 0


def test_unknown_report_receipt_survives_restart_without_replay(profile, monkeypatch):
    handler = Mock(return_value=RunResult("unknown", "unconfirmed_delivery"))
    monkeypatch.setattr(reports, "_report_handler", handler)
    trigger, execution = make_runtime(profile)
    dated(trigger)
    action = admit(trigger)[0]
    assert run_and_settle(trigger, execution, action).status == "unknown"
    assert trigger.store.actions("alice")[0]["state"] == "uncertain"
    reboot, _ = make_runtime(profile)
    admit(reboot)
    reboot.reconcile()
    assert len(reboot.store.actions("alice")) == 1
    handler.assert_called_once()


def test_public_payment_uses_existing_full_daily_lane_with_source_context(
    profile, monkeypatch
):
    observed = []

    def report(payload, ctx):
        observed.append(payload)
        return RunResult(
            "succeeded", "mock_report", deliveries={"feishu": {"status": "sent"}}
        )

    monkeypatch.setattr(reports, "_report_handler", report)
    trigger, execution = make_runtime(profile)
    trigger.store.create(
        "alice",
        {
            "label": "公开派息日",
            "event": {"kind": "dividend.next_payment"},
            "actions": [{"kind": "daily", "payload": {"chat_id": "chat-a"}}],
        },
        "payment",
        now=NOW,
    )
    snapshot = FactSnapshot(
        as_of=NOW, observed_at=NOW, wildcard_symbols=tuple(profile["stocks"])
    )
    snapshot.facts["events.dividend.next_payment"] = FactValue(
        value={
            "events": [
                {
                    "code": "601088",
                    "ex_date": "2026-10-20",
                    "payment_date": "2026-11-02",
                    "source": "announcement",
                    "source_url": "https://example.org/public-date",
                    "observed_at": NOW.isoformat(),
                }
            ]
        },
        status="available",
        observed_at=NOW,
    )
    trigger.evaluator.evaluate(snapshot, NOW)
    trigger._submit_pending(profile)
    action = trigger.store.actions("alice")[0]
    assert run_and_settle(trigger, execution, action).status == "succeeded"
    assert len(observed) == 1
    payload = observed[0]
    assert payload["kind"] == "daily"
    assert payload["config_snapshot"]["stocks"] == profile["stocks"]
    context = payload["config_snapshot"]["_trigger_context"]
    assert "2026-11-02" in context["reason"]
    assert "非券商账户实际到账确认" in context["reason"]
    assert (
        context["events"][0]["dividends"][0]["source_url"]
        == "https://example.org/public-date"
    )
    assert trigger.store.get("alice", 1)["state"] == "done"


def payment_trigger(profile):
    tr, ex = make_runtime(profile)
    tr.store.create(
        "alice",
        {
            "label": "公开派息日",
            "event": {"kind": "dividend.next_payment"},
            "actions": [{"kind": "daily", "payload": {"chat_id": "chat-a"}}],
        },
        "payment",
        now=NOW - timedelta(days=1),
    )
    return tr, ex


def test_degraded_refresh_persists_alert_until_real_recovery(profile):
    tr, ex = payment_trigger(profile)
    reporter = HealthReporter(ex)
    ex.store.owner_started("fixture")
    payload = {"dependencies": [PAYMENT], "key": tr._facts_key({PAYMENT}, profile, {})}
    tr._slow_key = payload["key"]

    def refresh(fact):
        snapshot = FactSnapshot(as_of=NOW, observed_at=NOW, facts={PAYMENT: fact})
        tr.fact_loader = lambda *a, **kw: snapshot
        run = ex.submit("triggers.refresh", payload, source="test")
        claim = ex.store.claim("fixture", "trigger_sources", ["triggers.refresh"])
        result = tr._refresh_slow(payload, SimpleNamespace(cancel_event=threading.Event()))
        assert ex.store.finish(run, claim["claim_token"], result)
        reporter.observe({}, issues=[])
        return result

    for _ in range(2):
        failure = refresh(FactValue(error="private provider error"))
        assert failure.status == "partial"
        assert failure.artifacts["source_checks"][PAYMENT]["status"] == "unavailable"
        assert len(reporter.health()["issues"]) == 1
    with ex.store.connection() as db:
        notices = db.execute("SELECT payload FROM execution_health_outbox").fetchall()
        assert len(notices) == 1
        assert "private" not in notices[0][0]
    summary = inspect_signals(tr.store.path, owner="alice", chat="chat-a")
    assert "派息日历采集失败" in describe_signals(summary, 1)
    assert not inspect_signals(tr.store.path, owner="bob", chat="chat-b")["source_checks"]
    empty = refresh(FactValue(status="available", value={"events": []}))
    assert empty.status == "succeeded"
    assert not reporter.health()["issues"]
    assert empty.artifacts["source_checks"][PAYMENT]["rows"] == 0
    with ex.store.connection() as db:
        assert db.execute(
            "SELECT count(*) FROM execution_health_outbox WHERE event_key LIKE '%:up'"
        ).fetchone()[0] == 1
    # A corrupt producer must never silence the normal failed-run path.
    run = ex.submit("triggers.refresh", payload, source="test")
    claim = ex.store.claim("fixture", "trigger_sources", ["triggers.refresh"])
    broken = RunResult("partial", "trigger_sources_incomplete")
    assert ex.store.finish(run, claim["claim_token"], broken)
    reporter.observe({})
    with ex.store.connection() as db:
        assert db.execute(
            "SELECT 1 FROM execution_health_outbox WHERE event_key=?", ("run:" + run,)
        ).fetchone()


def test_missed_daily_is_independent_of_evaluator_and_clears_only_on_enqueue(profile):
    tr, ex = payment_trigger(profile)
    schedule = {
        "events": [
            {"code": "601088", "ex_date": "2026-10-20", "payment_date": "2026-11-02"}
        ],
        "coverage": [{"status": "partial"}],
    }
    tr._payment_session = {"dividend_schedule": schedule}
    tr.started = True
    tr.clock = lambda: NOW + timedelta(seconds=tr.SOURCE_TIMEOUT_SECONDS - 1)
    assert tr.health()["missing_payment_reports"] == 0
    tr.clock = lambda: NOW + timedelta(seconds=tr.SOURCE_TIMEOUT_SECONDS)
    assert tr.health()["missing_payment_reports"] == 1
    assert tr.store.actions("alice") == []
    snapshot = FactSnapshot(
        as_of=NOW,
        observed_at=NOW,
        facts={PAYMENT: FactValue(status="partial", value=schedule)},
        wildcard_symbols=tuple(profile["stocks"]),
    )
    checks = source_checks({PAYMENT, DISCLOSURES}, snapshot)
    assert checks[PAYMENT] == {"status": "partial", "rows": 1, "gaps": 1}
    assert checks[DISCLOSURES]["status"] == "unavailable"
    tr.evaluator.evaluate(snapshot, tr.clock())
    assert tr.health()["missing_payment_reports"] == 1
    for _ in range(2):
        tr.evaluator.evaluate(snapshot, tr.clock())
        tr._submit_pending(profile)
        assert tr.health()["missing_payment_reports"] == 0
    action, = tr.store.actions("alice")
    assert ex.store.get(action["run_id"])["job_id"] == "reports.daily"


def test_automatic_source_recovery_after_restart_deduplicates(profile, monkeypatch):
    from src.triggers import snapshots

    profile["scheduler"] = {"data_collection_mode": "three_daily"}
    monkeypatch.setattr(snapshots, "load_report_snapshot", lambda _: {})
    tr, ex = payment_trigger(profile)
    ex.store.owner_started("fixture")
    payload = {"dependencies": [PAYMENT], "key": tr._facts_key({PAYMENT}, profile, {})}
    run = ex.submit("triggers.refresh", payload, source="trigger_sources")
    claim = ex.store.claim("fixture", "trigger_sources", ["triggers.refresh"])
    failure = RunResult("partial", "trigger_sources_incomplete")
    assert ex.store.finish(run, claim["claim_token"], failure)
    with ex.store.connection() as db:
        db.execute(
            "UPDATE execution_runs SET finished=?,created=? WHERE id=?",
            (NOW.timestamp(), NOW.timestamp(), run),
        )
    snapshot = FactSnapshot(as_of=NOW, observed_at=NOW,
                            wildcard_symbols=tuple(profile["stocks"]))
    snapshot.facts[PAYMENT] = FactValue(
        value={"events": [{"code": "601088", "ex_date": "2026-10-20",
                            "payment_date": "2026-11-02", "source": "announcement",
                            "observed_at": NOW.isoformat()}]},
        status="available", observed_at=NOW,
    )
    # No in-memory pending job or original snapshot is needed.
    tr.fact_loader = Mock(return_value=snapshot)
    tr._recover_sources(profile, NOW, {PAYMENT})
    assert tr._refresh_pending is None
    now = NOW + timedelta(seconds=tr.POLL_SECONDS)
    tr.clock = lambda: now
    tr._recover_sources(profile, now, {PAYMENT})
    tr._recover_sources(profile, now, {PAYMENT})
    assert ex.store.count_pending("triggers.refresh") == 1
    claim = ex.store.claim("fixture", "trigger_sources", ["triggers.refresh"])
    ctx = SimpleNamespace(cancel_event=threading.Event(), run_id=claim["id"])
    result = tr._refresh_slow(claim["payload"], ctx)
    assert result.status == "succeeded"
    assert result.artifacts["source_recovery"] == 1
    assert result.artifacts["actions_admitted"] == 1
    assert tr.fact_loader.call_args.kwargs["source_recheck"]
    assert ex.store.finish(claim["id"], claim["claim_token"], result)
    assert len(tr.store.actions("alice")) == 1
    assert ex.store.count_pending("reports.daily") == 1
    assert tr._refresh_slow(claim["payload"], ctx).status == "skipped"
    assert ex.store.count_pending("reports.daily") == 1


def test_source_recovery_budget_and_calendar_boundaries(profile, monkeypatch):
    from src.triggers import snapshots

    monkeypatch.setattr(snapshots, "load_report_snapshot", lambda _: {})
    tr, ex = payment_trigger(profile)
    payload = {"dependencies": [PAYMENT], "key": tr._facts_key({PAYMENT}, profile, {})}
    row = {"seq": 11, "status": "failed", "created": NOW.timestamp(),
           "finished": NOW.timestamp(), "payload": payload}
    tr._last_collection = lambda: row
    tr._recover_sources(profile, NOW + timedelta(days=1), {PAYMENT})
    tr._recover_sources(profile, NOW + timedelta(minutes=6), {DISCLOSURES})
    payload["source_recovery"] = len(tr.RECOVERY_DELAYS)
    tr._recover_sources(profile, NOW + timedelta(minutes=6), {PAYMENT})
    assert ex.store.count_pending("triggers.refresh") == 0


def test_overdue_disclosure_requires_a_linked_job(profile):
    tr, ex = make_runtime(profile)
    tr.store.create(
        "alice", {"event": {"kind": "announcement.q3_report"},
                  "actions": [{"kind": "brief", "payload": {"chat_id": "chat-a"}}]},
        "q3", now=NOW - timedelta(days=1),
    )
    event = {"kind": "announcement.q3_report", "symbol": "601088",
             "published_at": (NOW - timedelta(minutes=15)).isoformat(),
             "id": "quarterly", "report_period": "2026Q3"}
    snapshot = FactSnapshot(as_of=NOW, observed_at=NOW, events=[event])
    tr.started = True
    tr._slow_snapshot = snapshot
    assert tr.health()["missing_disclosure_reports"] == 1
    tr.evaluator.evaluate(snapshot, NOW)
    assert tr.health()["missing_disclosure_reports"] == 1
    tr._submit_pending(profile)
    assert ex.store.count_pending("reports.brief") == 1
    assert tr.health()["missing_disclosure_reports"] == 0
