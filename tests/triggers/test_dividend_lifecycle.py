"""Dated lifecycle admission; real HK bytes and explicitly synthetic edge cases."""

import hashlib
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
from zoneinfo import ZoneInfo

from src.data.dividend_events import DailyDividendEventResolver
from src.triggers import TriggerEvaluator, TriggerStore, normalize_spec
from src.triggers.dividend_lifecycle import KIND, PATH, event_text, targets
from src.triggers.facts import FactSnapshot, FactValue, load_trigger_facts
from src.triggers.models import collect_dependencies

ZONE = ZoneInfo("Asia/Shanghai")
FIXTURES = Path(__file__).parents[1] / "fixtures/report_fixes/hk"


def at(day, time="09:50"):
    return datetime.fromisoformat(f"2026-12-{day:02d}T{time}:00").replace(tzinfo=ZONE)


def spec(**changes):
    return {"label": "每次公开分红阶段", "event": {"kind": KIND}, **changes}


def row(code="09999", **changes):
    return {
        "code": code,
        "ex_date": "2026-12-14",
        "payment_date": "2026-12-16",
        "cash_per_share": 0.117,
        "currency": "USD",
        "source": "hk_dividend_schedule",
        "observed_at": at(11).isoformat(),
        **changes,
    }


def snapshot(rows=(), *, codes=("09999",), status="available", coverage=()):
    return FactSnapshot(
        at(11),
        at(11),
        wildcard_symbols=codes,
        facts={
            PATH: FactValue(
                {"events": list(rows), "coverage": list(coverage)},
                status=status,
                observed_at=at(11),
            )
        },
    )


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    blocked = Mock(side_effect=AssertionError("network forbidden"))
    monkeypatch.setattr("requests.sessions.Session.request", blocked)
    monkeypatch.setattr("socket.socket.connect", blocked)
    yield
    blocked.assert_not_called()


@pytest.fixture
def store(tmp_path):
    return TriggerStore(tmp_path / "lifecycle.sqlite3")


@pytest.fixture
def real_schedule(monkeypatch):
    manifest = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf8"))
    sample = next(s for s in manifest["samples"] if s["code"] == "09999")
    raw = (FIXTURES / sample["file"]).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == sample["sha256"]
    resolver = DailyDividendEventResolver({})
    monkeypatch.setattr(
        resolver, "_get", lambda url: SimpleNamespace(text=raw.decode("utf8"))
    )
    monkeypatch.setattr(resolver, "_stored_action_events", lambda *a, **kw: [])
    result = resolver.public_schedule(
        {},
        pd.DataFrame({"stock_code": ["09999"]}),
        as_of=at(11).date(),
        include_ex_date_only=True,
    )
    # Fixture replay keeps its original acquisition time, not today's clock.
    for item in result["events"]:
        item["observed_at"] = sample["retrieved_at"]
    return result


def test_real_09999_timeline_and_restart(store, real_schedule):
    store.create("alice", spec(), "create", now=at(11))
    facts = snapshot(real_schedule["events"])
    evaluator = TriggerEvaluator(store)
    assert evaluator.evaluate(facts, at(11)) == []
    assert evaluator.next_deadline(at(11)) == at(14)
    assert evaluator.evaluate(facts, at(14, "09:49")) == []
    actions = evaluator.evaluate(facts, at(14))
    assert len(actions) == 1
    context = actions[0]["context"]
    assert context["event_id"] == "dividend:lifecycle:2026-12-14"
    assert [
        (r["stage"], r["ex_date"], r["payment_date"]) for r in context["events"]
    ] == [("payment_date", "2026-12-02", "2026-12-14")]
    assert context["events"][0]["cash"] == 0.117
    restarted = TriggerEvaluator(TriggerStore(store.path))
    assert restarted.evaluate(facts, at(14, "19:00")) == []
    assert restarted.evaluate(facts, at(15)) == []
    assert store.get("alice", 1)["state"] == "active"


def test_same_day_all_stages_codes_one_occurrence_then_next_date(store):
    store.create("alice", spec(), "create", now=at(11))
    facts = snapshot(
        [row(payment_date="2026-12-14"), row("01339")], codes=("09999", "01339")
    )
    evaluator = TriggerEvaluator(store)
    actions = evaluator.evaluate(facts, at(14))
    assert len(actions) == 1
    assert len(actions[0]["context"]["events"]) == 3
    assert evaluator.evaluate(facts, at(14, "11:00")) == []
    assert evaluator.evaluate(facts, at(15)) == []
    assert len(evaluator.evaluate(facts, at(16))) == 1


def test_verified_plan_outage_keeps_original_provenance(store):
    store.create("alice", spec(), "create", now=at(11))
    evaluator = TriggerEvaluator(store)
    evaluator.evaluate(snapshot([row()]), at(11))
    assert evaluator.next_deadline(at(11)) == at(14)
    restarted = TriggerEvaluator(TriggerStore(store.path))
    failed = snapshot(status="unknown")
    actions = restarted.evaluate(failed, at(14))
    event = actions[0]["context"]["events"][0]
    assert event["last_verified_at"] == at(11).isoformat()
    assert event["freshness"] == "unconfirmed"
    assert "本次未重新核实（source_unavailable）" in event_text(event)
    assert restarted.evaluate(failed, at(15)) == []


@pytest.mark.parametrize("status", ["unknown", "available", "partial"])
def test_no_record_never_invents_target(store, status):
    store.create("alice", spec(), "create", now=at(11))
    evaluator = TriggerEvaluator(store)
    assert evaluator.evaluate(snapshot(status=status), at(14)) == []
    state = json.loads(store.evaluation_state("alice", 1)["event_state"])
    assert state["status"] == "waiting_for_data"
    diagnostic = json.loads(store.evaluation_state("alice", 1)["diagnostic"])
    assert diagnostic["status"] == "waiting_for_data"
    assert diagnostic["verification"] == []


def test_cancellation_and_stale_rows_do_not_resurrect(store):
    store.create("alice", spec(), "create", now=at(11))
    evaluator = TriggerEvaluator(store)
    evaluator.evaluate(snapshot([row()]), at(11))
    evaluator.evaluate(snapshot([row(cancelled=True)]), at(12))
    assert evaluator.evaluate(snapshot(status="unknown"), at(14)) == []
    assert evaluator.evaluate(snapshot([row(freshness="unconfirmed")]), at(14)) == []


def test_partial_source_failure_not_empty_success(store):
    store.create("alice", spec(), "create", now=at(11))
    evaluator = TriggerEvaluator(store)
    evaluator.evaluate(snapshot([row()]), at(11))
    facts = snapshot(
        [row()],
        status="partial",
        coverage=[
            {
                "code": "09999",
                "source": "hk_dividend_schedule",
                "status": "unavailable",
            }
        ],
    )
    event = evaluator.evaluate(facts, at(14))[0]["context"]["events"][0]
    assert event["verification"] == "source_unavailable"


def test_empty_success_not_claimed_reverified(store):
    store.create("alice", spec(), "create", now=at(11))
    evaluator = TriggerEvaluator(store)
    evaluator.evaluate(snapshot([row()]), at(11))
    event = evaluator.evaluate(snapshot(), at(14))[0]["context"]["events"][0]
    assert event["verification"] == "not_observed"
    assert event["last_verified_at"] == at(11).isoformat()


def test_ex_only_opt_in_public_source_and_legacy_unchanged(monkeypatch):
    resolver = DailyDividendEventResolver({})
    monkeypatch.setattr(resolver, "_stored_action_events", lambda *a, **kw: [])
    announcements = {
        "601088": [
            {
                "llm_extracted_dividend": {
                    "success": True,
                    "ex_rights_date": "2026-12-14",
                }
            }
        ]
    }
    frame = pd.DataFrame({"stock_code": ["601088"]})
    assert (
        resolver.public_schedule(announcements, frame, as_of=at(11).date())["events"]
        == []
    )
    result = resolver.public_schedule(
        announcements, frame, as_of=at(11).date(), include_ex_date_only=True
    )
    normalized = normalize_spec(spec())["event"]
    _, candidates = targets(
        normalized, {}, snapshot(result["events"], codes=("601088",)), at(14)
    )
    event = candidates[0]["context"]["events"][0]
    assert event["stage"] == "ex_date"
    assert "派息日待确认/缺少" in event_text(event)


@pytest.mark.parametrize("scope,expected", [(None, ["09999"]), (["01339"], ["01339"])])
def test_explicit_scope_vs_dynamic_pool(store, scope, expected):
    event = {"kind": KIND, **({"symbols": scope} if scope is not None else {})}
    store.create("alice", spec(event=event), "create", now=at(11))
    actions = TriggerEvaluator(store).evaluate(snapshot([row(), row("01339")]), at(14))
    assert [r["code"] for r in actions[0]["context"]["events"]] == expected


def test_removed_pool_and_pause_delete_do_not_fire(store):
    store.create("alice", spec(), "create", now=at(11))
    evaluator = TriggerEvaluator(store)
    evaluator.evaluate(snapshot([row()]), at(11))
    assert evaluator.evaluate(snapshot(codes=()), at(14)) == []
    store.pause("alice", 1, now=at(14))
    assert evaluator.evaluate(snapshot([row()]), at(14)) == []
    store.resume("alice", 1, now=at(15))
    assert evaluator.evaluate(snapshot([row()]), at(15)) == []
    store.remove("alice", [1], now=at(16))
    assert evaluator.evaluate(snapshot([row()]), at(16)) == []


def test_once_first_date_only(store):
    store.create("alice", spec(match_policy="once"), "create", now=at(11))
    evaluator = TriggerEvaluator(store)
    assert len(evaluator.evaluate(snapshot([row()]), at(14))) == 1
    assert evaluator.evaluate(snapshot([row()]), at(16)) == []


@pytest.mark.parametrize(
    "change",
    [
        {"stages": []},
        {"stages": ["announced"]},
        {"stages": "ex_date"},
        {"symbols": []},
        {"symbols": [None]},
        {"notify_at": "25:00"},
        {"day_offsets": [0]},
        {"timezone": "UTC"},
    ],
)
def test_invalid_event_fields(change):
    with pytest.raises((ValueError, TypeError)):
        normalize_spec(spec(event={"kind": KIND, **change}))


@pytest.mark.parametrize(
    "change",
    [
        {"match_policy": "level"},
        {"actions": [{"kind": "daily"}, {"kind": "brief"}]},
        {"condition": {"field": "quotes.09999.last", "op": "gt", "value": 1}},
        {"schedule": {"kind": "daily", "at": "09:50"}},
    ],
)
def test_invalid_combined_fields(change):
    with pytest.raises(ValueError):
        normalize_spec(spec(**change))


def test_normalization_defaults_and_idempotence():
    value = normalize_spec(spec())
    assert value["match_policy"] == "edge"
    assert value["event"] == {
        "kind": KIND,
        "stages": ["ex_date", "payment_date"],
        "notify_at": "09:50",
        "timezone": "Asia/Shanghai",
    }
    assert value["actions"] == [{"kind": "daily", "payload": {}}]
    assert normalize_spec(value) == value


def test_fact_alias_and_explicit_dependency(monkeypatch):
    config = {"stocks": ["09999"]}
    source = Mock(return_value={"events": [], "status": "available"})
    monkeypatch.setattr(DailyDividendEventResolver, "public_schedule", source)
    from src.data.announcement_fetcher import AnnouncementFetcher

    monkeypatch.setattr(
        AnnouncementFetcher, "fetch_announcements_status", lambda *a, **kw: {}
    )
    deps = collect_dependencies(
        normalize_spec(spec(event={"kind": KIND, "symbols": ["01339"]}))
    )
    facts = load_trigger_facts(deps, config, as_of=at(11))
    assert facts.resolve(PATH).status == "available"
    assert source.call_args.kwargs["include_ex_date_only"] is True
    assert source.call_args.args[1]["stock_code"].tolist() == ["01339", "09999"]
    assert facts.wildcard_symbols == ("09999",)


def test_past_creation_and_missed_day_never_catch_up(store):
    store.create("alice", spec(), "create", now=at(15))
    assert (
        TriggerEvaluator(store).evaluate(snapshot([row(payment_date=None)]), at(15))
        == []
    )


def test_tools_preview_create_list_and_legacy_record_unchanged(store, real_schedule):
    from src.interactive.assistant.trigger_tools import (
        TriggerTools,
        trigger_tool_schema,
    )
    from src.triggers.catalog import build_report_field_catalog

    legacy = store.create(
        "alice",
        {
            "label": "existing next payment",
            "event": {"kind": "dividend.next_payment"},
            "actions": [{"kind": "daily"}],
        },
        "existing",
        now=at(11),
    )
    tools = TriggerTools(
        store,
        "alice",
        "chat",
        now=at(11),
        message_id="new-lifecycle",
        catalog=build_report_field_catalog(),
        lifecycle_snapshot=snapshot(real_schedule["events"]),
    )
    assert build_report_field_catalog().resolve(PATH)
    schema = trigger_tool_schema()[0]["function"]["parameters"]
    assert "preview" in schema["properties"]["action"]["enum"]
    preview = tools.execute({"action": "preview", "spec": spec()})
    assert preview["status"] == "preview"
    assert preview["data"]["next_date"] == "2026-12-14"
    assert preview["data"]["events"][0]["stage"] == "payment_date"
    assert preview["data"]["schedule_preview"] == [
        {"code": "09999", "stage": "ex_date", "next_date": None},
        {"code": "09999", "stage": "payment_date", "next_date": "2026-12-14"},
    ]
    for text in ("#18", "尚未创建", "非券商实际到账", "09999", "持续"):
        assert text in preview["message"]
    assert len(store.active()) == 1
    created = tools.execute({"action": "create", "spec": spec()})
    assert created["status"] == "created", created
    assert "2026-12-14" in created["message"]
    assert store.get("alice", 2)["spec"]["match_policy"] == "edge"
    listed = tools.execute({"action": "get", "number": 2})
    assert "#18" in listed["message"]
    assert store.get("alice", 1) == legacy
    assert (
        tools.execute(
            {
                "action": "preview",
                "spec": spec(event={"kind": KIND, "stages": ["wrong"]}),
            }
        )["status"]
        == "needs_clarification"
    )


def test_tools_once_brief_and_source_failure_are_explicit(store):
    from src.interactive.assistant.trigger_tools import TriggerTools

    tools = TriggerTools(
        store,
        "alice",
        "chat",
        now=at(11),
        message_id="brief-once",
        lifecycle_provider=Mock(side_effect=OSError("unavailable")),
    )
    reply = tools.execute(
        {
            "action": "preview",
            "spec": spec(
                match_policy="once",
                actions=[{"kind": "brief"}],
            ),
        }
    )
    assert reply["status"] == "preview"
    assert reply["data"]["source_error"] == "OSError"
    assert "仅首个日期一次" in reply["message"]
    assert "等待数据" in reply["message"]
    assert store.active() == []


def test_runtime_due_lane_uses_persisted_plan_without_network(store, monkeypatch):
    import threading

    from src.triggers.runtime import TriggerRuntime

    store.create("alice", spec(), "create", now=at(11))
    evaluator = TriggerEvaluator(store)
    evaluator.evaluate(snapshot([row(payment_date=None)]), at(11))
    runtime = object.__new__(TriggerRuntime)
    runtime.store = store
    runtime.evaluator = evaluator
    runtime._snapshot = None
    config = {"stocks": ["09999"]}
    # Validate the real due-lane contract with a temporary execution DB path.
    monkeypatch.setattr("src.triggers.runtime.runtime_path", lambda config: store.path)
    runtime.execution = SimpleNamespace(store=SimpleNamespace(path=store.path))
    runtime.config_provider = lambda: config
    runtime.clock = lambda: at(14)
    runtime._submit_pending = Mock()
    runtime.reconcile = Mock()
    runtime._arm = Mock()
    assert runtime._has_unseen_due(store.active(), at(14))
    runtime._due({}, SimpleNamespace(cancel_event=threading.Event()))
    runtime._submit_pending.assert_called_once_with(config)
    assert not runtime._has_unseen_due(store.active(), at(14))
    runtime.config_path = store.path.parent / "test.yaml"
    binding = runtime._binding(store.claim_pending(now=at(14))[0], "测试公开分红")
    assert "非券商实际到账" in binding["reason"]
    assert "source_unavailable" in binding["reason"]
    assert binding["events"][0]["events"][0]["payment_note"] == "派息日待确认/缺少"


def test_sgx_ex_only_is_opt_in_and_does_not_relax_invalid_pay_date():
    from src.data.dividend_events import _sgx_component, _SGXDividendError

    # Synthetic missing-field mutation of a captured official SGX record.
    path = FIXTURES.parent / "sgx/G3B.SI.details.json"
    detail = json.loads(path.read_text(encoding="utf8"))[0]
    detail["fields"].pop("pay date")
    with pytest.raises(_SGXDividendError):
        _sgx_component(detail)
    component = _sgx_component(detail, include_ex_date_only=True)
    assert component["ex_date"]
    assert not component["payment_date"]
    detail["fields"]["pay date"] = ["not a date"]
    with pytest.raises(_SGXDividendError):
        _sgx_component(detail, include_ex_date_only=True)
