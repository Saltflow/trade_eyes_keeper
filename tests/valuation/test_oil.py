"""P5 offline checks. Yahoo metadata and historical daily bars are separate captures."""

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
import yaml
from test_profiles import ARGS, NOW, _caps, _fixture, _write

from src.core import report_execution
from src.core.execution import ExecutionRuntime, ExecutionStore, RunResult
from src.data.oil_prices import oil_fact, series_spec
from src.interactive.assistant.valuation_trigger_tools import _oil_authorized, _rule
from src.notification.valuation_context import valuation_summary
from src.triggers.delivery import TriggerChatNotifier, binding_status
from src.triggers.facts import load_trigger_facts
from src.triggers.runtime import TriggerRuntime
from src.valuation import Rejected
from src.valuation.jobs import ValuationJobs
from src.valuation.profiles import build_profile
from src.valuation.triggers import ValuationTriggers, _scope

DATA = json.loads((Path(__file__).parent / "oil/yahoo.json").read_bytes())
OIL = {
    "symbol": "00883",
    "benchmark": "Brent",
    "series_id": "brent",
    "value": 50,
    "op": "lte",
    "unit": "USD/bbl",
    "on_hit": "default_model",
}
PATH = "commodities.brent.last"
CTX = SimpleNamespace(cancel_event=threading.Event())


def chart(key="brent", **changes):
    return {
        "chart": {
            "error": None,
            "result": [{"meta": dict(DATA[key]["meta"], **changes)}],
        }
    }


def utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc)


@pytest.mark.parametrize("key", ["brent", "wti"])
def test_yahoo_capture_and_age(key):
    spec = series_spec(key, {})
    meta = DATA[key]["meta"]
    assert spec["url"] == DATA[key]["url"]
    now = utc(meta["regularMarketTime"])
    path = f"commodities.{key}.last"
    provider = Mock(return_value=chart(key))
    result = load_trigger_facts({path}, {}, as_of=now, providers={"oil": provider})
    fact = result.resolve(path)
    assert fact.status == "available" and fact.value == meta["regularMarketPrice"]
    assert fact.as_of == now and fact.oil["series"] == spec
    assert oil_fact(key, {}, chart(key), NOW).error == "stale"
    boundary = now + timedelta(seconds=spec["max_age_seconds"])
    assert oil_fact(key, {}, chart(key), boundary).status == "available"
    assert (
        oil_fact(key, {}, chart(key), boundary + timedelta(seconds=1)).error == "stale"
    )
    assert oil_fact(key, {}, chart(key), now - timedelta(seconds=1)).error == "future"
    assert oil_fact(key, {}, None, now).status == "unknown"
    load_trigger_facts(set(), {}, as_of=now, providers={"oil": provider})
    provider.assert_called_once()


@pytest.fixture
def rig(tmp_path, runner, monkeypatch):
    for ch in ("NOTIFICATIONS", "EMAIL", "TELEGRAM", "FEISHU"):
        monkeypatch.delenv("SKIP_" + ch, raising=False)
    cfg = {
        "storage": {"data_dir": str(tmp_path)},
        "stocks": yaml.safe_load(Path("config/config.yaml").read_bytes())["stocks"],
        "notification": {"feishu": {"enabled": True}, "email": {"enabled": True}},
    }
    path = report_execution.runtime_path(cfg)
    r = SimpleNamespace(
        cfg=cfg,
        now=utc(DATA["brent"]["meta"]["regularMarketTime"]),
        chart=chart(),
        exports=[],
        reports=[],
        failure=None,
        delivery="succeeded",
        args={"action": "create", "kind": "oil_price", "oil": OIL.copy()},
    )
    monkeypatch.setattr("src.valuation.snapshots.utcnow", lambda: NOW)
    r.provider = Mock(side_effect=lambda spec, timeout: r.chart)

    def load(*a, **kw):
        return load_trigger_facts(*a, providers={"oil": r.provider}, **kw)

    def boot():
        r.runtime = ExecutionRuntime(ExecutionStore(path))
        r.jobs = ValuationJobs(r.runtime, runner)
        r.trigger = TriggerRuntime(
            cfg,
            r.runtime,
            clock=lambda: r.now,
            fact_loader=load,
            config_provider=lambda: cfg,
        )
        r.store = r.trigger.store
        r.api = ValuationTriggers(
            r.store, r.jobs, lambda: cfg, clock=lambda: r.now, fact_loader=load
        )

    r.boot = boot
    boot()
    runner.root.mkdir()
    r.scope = _scope("alice", "chat", "p")

    def fixed():
        saved = r.jobs.snapshots.profiles.save(
            r.scope,
            "prepare",
            "request",
            "explicit",
            "prepare_profile",
            build_profile(ARGS),
        )
        r.args["oil"].update(on_hit="fixed_profile", profile_id=saved["profile_id"])
        return saved

    r.fixed = fixed

    # Exercise the real runner through command construction and receipt parsing.
    # Replace only the external process with P4's two pinned package captures.
    monkeypatch.setattr(runner, "_verify_installation", lambda: "1.6.0")

    def export(command, *_):
        if command == ["export-capabilities"]:
            return 0, json.dumps(_caps()).encode()
        assert command[0] == "export"
        profile = (
            json.loads(Path(command[-1]).read_bytes())
            if "--profile" in command
            else None
        )
        snapshot = Path(command[3]).parent.name
        r.exports.append((command[1], "--refresh" in command, profile))
        if r.failure:
            raise Rejected(r.failure)
        env, raw, md, receipt = _fixture("v2-50" if profile else "v1")
        _write(runner.root / snapshot, env, raw, md)
        return 0, json.dumps(receipt).encode()

    monkeypatch.setattr(runner, "_run", export)

    def report(payload, ctx):
        config = payload["config_snapshot"]
        assert binding_status(config, run_id=ctx.run_id) == "allowed"
        assert config["stocks"] == cfg["stocks"]
        summary = valuation_summary(config)
        r.reports.append(summary)
        if payload["kind"] == "brief":
            # Real full-pool renderer. Leave unavailable quotes blank.
            frame = pd.DataFrame(
                [
                    {"stock_code": str(code), "quote_status": "unavailable"}
                    for code in cfg["stocks"]
                ]
            )
            session = SimpleNamespace(get_all_dataframe=lambda: frame)
            elements = TriggerChatNotifier(config)._prepare_brief_report(session, {})[
                "card"
            ]["body"]["elements"]
            assert elements[0]["content"].startswith("油价条件命中")
            assert len(elements[1]["rows"]) == len(cfg["stocks"])
        config["_trigger_context"]["valuation_hits"][0]["observed"]["last"] = 999
        assert binding_status(config, run_id=ctx.run_id) == "invalid"
        return RunResult(
            r.delivery, "quality_gate" if r.delivery == "failed" else "offline"
        )

    monkeypatch.setattr(report_execution, "_report_handler", report)

    def preview():
        p = r.api.preview("alice", "chat", "p", r.args)
        assert p["state"] == "requires_confirmation", p
        r.token = p["data"]["confirmation_token"]
        assert r.api.activate("alice", "chat", "p", r.token)
        return p

    def confirm():
        return r.api.confirm(
            "alice",
            "chat",
            "c",
            {"confirmation_token": r.token},
            "确认估值规则 " + r.token,
        )

    def tick():
        return r.trigger._oil({}, CTX)

    def hit():
        return r.store.get("alice", 1)["valuation_binding"]["hit"]

    def settle():
        r.trigger._submit_pending(cfg)
        run = hit()["evaluation_run_id"]
        r.runtime.start()
        r.runtime.wait(run, timeout=20)
        r.trigger._submit_pending(cfg)
        [action] = r.store.actions("alice")
        report = r.runtime.wait(action["run_id"], timeout=20)
        assert report["status"] == r.delivery, report
        r.trigger.reconcile()
        r.trigger._submit_pending(cfg)
        return hit()

    r.preview, r.confirm, r.tick, r.hit, r.settle = preview, confirm, tick, hit, settle
    yield r
    r.runtime.stop(drain=True)


@pytest.mark.parametrize("fixed", [False, True])
def test_historical_crossing_once_restart_and_full_report(rig, fixed):
    r = rig
    if fixed:
        r.fixed()
    assert r.tick().status == "skipped"
    r.provider.assert_not_called()

    def replay(i):
        # Replay daily close values on a controlled clock, not live tick evidence.
        bar = DATA["history"]
        t = bar["timestamp"][i]
        r.now = utc(t)
        r.chart = chart(
            regularMarketTime=t,
            regularMarketPrice=bar["close"][i],
            currentTradingPeriod={"regular": {"start": t, "end": t + 86400}},
        )

    replay(0)
    p = r.preview()
    rule = p["data"]["rules"][0]
    assert "BZ=F" in _rule(rule) and not rule["satisfied"]
    assert not r.store.active() and not r.exports
    receipt = r.confirm()
    assert receipt["state"] == "committed", receipt
    assert r.confirm() == receipt
    assert (
        receipt["data"]["rules"][0]["expires_at"]
        == (r.now + timedelta(days=90)).isoformat()
    )
    r.tick()
    assert not r.runtime.store.list_runs(job_id="valuation.export") and not r.exports
    replay(1)
    r.tick()
    assert r.hit()["result_state"] == "waiting"
    assert not r.store.claim_pending()
    calls = r.provider.call_count
    assert r.tick().status == "skipped"
    r.boot()
    assert r.tick().status == "skipped"
    assert r.provider.call_count == calls
    hit = r.settle()
    assert hit["result_state"] == "ready", hit
    assert r.exports == [("0883.HK", True, build_profile(ARGS) if fixed else None)]
    assert len(r.reports) == 1
    summary = r.reports[0]
    for text in (
        "00883",
        "49.9900016784668",
        "HKD",
        "2026-12-11",
        "悲观",
        "基准",
        "乐观",
        "外部价格仅用于触发",
        "18.7588" if fixed else "30.7071",
    ):
        assert text in summary
    assert (
        r.jobs.query(
            r.scope, "q", {"op": "status", "job_id": hit["evaluation_job_id"]}, "m"
        )["state"]
        == "ready"
    )
    assert r.store.get("alice", 1)["state"] == "done"
    assert len(r.runtime.store.list_runs(job_id="valuation.export")) == 1


@pytest.mark.parametrize(
    ("failure", "delivery"),
    [("timeout", "failed"), ("profile_mismatch", "unknown"), (None, "failed")],
)
def test_boundary_immediate_consumption_and_failure_receipts(rig, failure, delivery):
    r = rig
    if failure == "profile_mismatch":
        r.fixed()
    else:
        r.failure = failure
    r.delivery = delivery
    r.chart = chart(regularMarketPrice=50)
    assert r.preview()["warnings"] and not r.exports
    receipt = r.confirm()
    assert receipt["data"]["rules"][0]["status"] == "consumed"
    assert not r.store.claim_pending()
    if failure == "profile_mismatch":
        with r.store.transaction() as db:
            db.execute("UPDATE valuation_profiles SET hash='invalid'")
    hit = r.settle()
    assert hit["observed"]["last"] == 50 and "50 ≤ 50" in r.reports[0]
    if failure:
        assert hit["failure"] == failure and failure in r.reports[0]
        assert "HKD/股" not in r.reports[0]
    action = r.store.actions("alice")[0]
    assert action["state"] == ("uncertain" if delivery == "unknown" else "failed")
    assert len(r.exports) == (0 if failure == "profile_mismatch" else 1)
    assert r.tick().status == "skipped"
    assert len(r.runtime.store.list_runs(job_id="valuation.export")) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"regularMarketPrice": None},
        {"regularMarketPrice": float("nan")},
        {"regularMarketTime": None},
        {"regularMarketTime": 1797026374},
        {"regularMarketTime": 1797020000},
        {"currency": "CNY"},
        {"symbol": "CL=F"},
        {"currentTradingPeriod": {}},
        {"rollUnknown": True},
        {"exchangeTimezoneName": "UTC"},
        None,
    ],
)
def test_unknown_never_consumes(rig, change):
    r = rig
    r.preview()
    assert r.confirm()["state"] == "committed"
    r.chart = (
        chart(**{"regularMarketPrice": 49, **change}) if change is not None else None
    )
    r.tick()
    assert r.trigger.evaluator.last_outcomes[0]["truth"] == "unknown"
    assert not r.store.actions("alice") and not r.exports
    assert not r.store.evaluation_state("alice", 1)["fired_once"]


@pytest.mark.parametrize(
    "change",
    [
        {"series_id": "wti"},
        {"series_id": "../x"},
        {"symbol": "601318"},
        {"value": float("inf")},
        {"op": "gte"},
        {"on_hit": "fixed_profile"},
        {"on_hit": "fixed_profile", "profile_id": "foreign"},
        {"profile_id": "extra"},
    ],
)
def test_invalid_binding(rig, change):
    rig.args["oil"].update(change)
    assert rig.api.preview("alice", "chat", "p", rig.args)["state"] == "failed"
    rig.provider.assert_not_called()


def test_wti_and_crossing_during_confirmation(rig):
    r = rig
    r.args["oil"].update(benchmark="WTI", series_id="wti")
    r.now = utc(DATA["wti"]["meta"]["regularMarketTime"])
    r.chart = chart("wti")
    assert "CL=F" in _rule(r.preview()["data"]["rules"][0])
    r.chart = chart("wti", regularMarketPrice=49)
    assert r.confirm()["error"]["code"] == "preview_changed"
    assert not r.store.active()
    with pytest.raises(ValueError, match="valuation_trigger_preview"):
        r.store.create(
            "alice",
            {
                "actions": [{"kind": "brief"}],
                "condition": {"field": PATH, "op": "lte", "value": 50},
            },
            "bypass",
        )


def test_text_authority():
    assert _oil_authorized("等 Brent 跌到 50 再估 00883", OIL)
    for text in (
        "油价50",
        "WTI跌到50",
        "Brent涨到50",
        "Brent跌到50估值600938",
        "实现油价跌到50估值00883",
        "Brent跌到500",
        "Brent跌到50.5",
        "不要等布伦特跌至50再估",
        "Brent跌到50元",
        "按公司实现油价50估",
    ):
        assert not _oil_authorized(text, OIL)


def test_slow_oil_never_holds_ordinary_work(rig, monkeypatch):
    r = rig
    r.trigger._timer()
    assert not r.runtime.store.list_runs(job_id="triggers.oil")
    r.preview()
    r.confirm()
    entered, release = threading.Event(), threading.Event()

    def slow(*args):
        entered.set()
        assert release.wait(15)
        return chart(regularMarketPrice=50)

    r.provider.side_effect = slow
    r.store.create(
        "alice",
        {
            "condition": {"field": "quotes.00883.last", "op": "lte", "value": 50},
            "actions": [{"kind": "daily", "payload": {"chat_id": "chat"}}],
        },
        "ordinary",
        now=r.now,
    )
    from src.triggers.facts import FactSnapshot, FactValue

    normal = threading.Event()
    loader = r.trigger.fact_loader

    def load(paths, *args, **kwargs):
        if paths == {PATH}:
            return loader(paths, *args, **kwargs)
        assert paths == {"quotes.00883.last"}
        normal.set()
        return FactSnapshot(
            r.now,
            r.now,
            {
                "quotes.00883.last": FactValue(
                    value=20,
                    status="available",
                    as_of=r.now,
                    observed_at=r.now,
                    source="fixture",
                    security="00883",
                )
            },
        )

    delivered = threading.Event()

    def report(payload, ctx):
        assert payload["kind"] == "daily"
        assert not valuation_summary(payload["config_snapshot"])
        delivered.set()
        return RunResult("succeeded")

    monkeypatch.setattr(report_execution, "_report_handler", report)
    r.trigger.fact_loader = load
    r.trigger._timer()
    r.runtime.start()
    try:
        assert entered.wait(10)
        assert normal.wait(10)
        assert delivered.wait(10)
        assert not r.exports
    finally:
        release.set()
    assert r.runtime.wait(r.trigger._pending_oil, timeout=15)["status"] == "succeeded"
    assert r.hit()["evaluation_run_id"]
    assert r.store.actions("alice", 1)[0]["state"] == "pending"


def test_lost_run_after_restart_fail_closed(rig):
    r = rig
    r.chart = chart(regularMarketPrice=50)
    r.preview()
    r.confirm()
    r.trigger._submit_pending(r.cfg)
    with r.store.transaction() as db:
        db.execute(
            "UPDATE execution_runs SET status='unknown',reason='owner_offline' WHERE job_id='valuation.export'"
        )
    r.boot()
    hit = r.settle()
    assert hit["failure"] == "owner_offline" and not r.exports
    assert "owner_offline" in r.reports[0]
    assert len(r.runtime.store.list_runs(job_id="valuation.export")) == 1


def test_pause_resume_expiry_and_stale_weekend(rig):
    r = rig
    r.now = NOW
    p = r.preview()
    rule = p["data"]["rules"][0]
    assert rule["satisfied"] is None and "stale" in _rule(rule)
    group = r.confirm()["data"]["group_id"]
    r.args = {"action": "pause", "group_id": group}
    r.preview()
    assert r.confirm()["state"] == "committed"
    calls = r.provider.call_count
    assert r.tick().status == "skipped" and r.provider.call_count == calls
    r.args["action"] = "resume"
    r.preview()
    assert r.confirm()["state"] == "committed"
    r.now += timedelta(days=90)
    assert r.tick().status == "skipped"
    r.trigger.evaluator.evaluate(now=r.now, check_prices=False)
    assert r.store.get("alice", 1)["valuation_binding"]["blocked"] == "expired"
    assert not r.exports


def test_revocation_while_queued_cannot_start_export(rig):
    r = rig
    r.chart = chart(regularMarketPrice=50)
    r.preview()
    group = r.confirm()["data"]["group_id"]
    r.trigger._submit_pending(r.cfg)
    run = r.hit()["evaluation_run_id"]
    r.args = {"action": "remove", "group_id": group}
    r.preview()
    assert r.confirm()["state"] == "committed"
    r.runtime.start()
    result = r.runtime.wait(run, timeout=15)
    assert result["reason"] == "cancelled"
    assert not r.exports and not r.reports and not r.store.active()


def test_three_daily_wti_only_due_slot_and_full_daily(rig):
    r = rig
    r.args.update(report="daily")
    r.args["oil"].update(benchmark="WTI", series_id="wti")
    r.now = utc(DATA["wti"]["meta"]["regularMarketTime"])
    r.cfg["scheduler"] = {"data_collection_mode": "three_daily", "run_time": "06:00"}
    r.chart = chart("wti")
    rule = r.preview()["data"]["rules"][0]
    assert "06:00" in _rule(rule)
    assert r.confirm()["state"] == "committed"
    r.trigger._timer()
    assert not r.runtime.store.list_runs(job_id="triggers.oil")
    r.now += timedelta(minutes=1)
    r.chart = chart(
        "wti", regularMarketPrice=49, regularMarketTime=int(r.now.timestamp())
    )
    r.trigger._timer()
    r.trigger._timer()
    [run] = r.runtime.store.list_runs(job_id="triggers.oil")
    r.runtime.start()
    assert r.runtime.wait(run["id"], timeout=15)["status"] == "succeeded"
    assert r.settle()["observed"]["series"]["symbol"] == "CL=F"
    assert len(r.exports) == 1 and len(r.reports) == 1
    assert r.store.actions("alice")[0]["kind"] == "daily"


def test_confirm_binding_changes_and_profile_scope(rig):
    r = rig
    r.fixed()
    proposal = r.preview()
    assert proposal["data"]["rules"][0]["profile_ref"]["profile_hash"]
    assert (
        r.api.preview("alice", "other", "p", r.args)["error"]["code"]
        == "profile_mismatch"
    )
    r.cfg["oil_prices"] = {"max_age_seconds": 30}
    assert r.confirm()["error"]["code"] == "preview_changed"
    assert not r.store.active() and not r.exports
