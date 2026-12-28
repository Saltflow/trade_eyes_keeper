"""Exercise the same persisted rules, sampling jobs and report queue as stock lines."""

from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace

import pytest

from src.core.execution import ExecutionRuntime, ExecutionStore
from src.core.report_execution import runtime_path
from src.notification.valuation_context import valuation_summary
from src.triggers import option_watch
from src.triggers.delivery import binding_status
from src.triggers.models import normalize_spec
from src.triggers.runtime import TriggerRuntime
from src.valuation.triggers import ValuationTriggers


@pytest.mark.parametrize("report", ["brief", "daily"])
def test_market_batch_to_report(tmp_path, monkeypatch, report):
    cfg = {
        "storage": {"data_dir": str(tmp_path)},
        "scheduler": {"data_collection_mode": "three_daily", "run_time": "09:50"},
        "notification": {"feishu": {"enabled": True}},
    }
    now = datetime.fromisoformat("2026-12-25T09:49:00+08:00")
    runtime = ExecutionRuntime(ExecutionStore(runtime_path(cfg)))
    trigger = TriggerRuntime(cfg, runtime, clock=lambda: now)
    trigger.option_runner = object()
    api = ValuationTriggers(trigger.store, None, lambda: cfg, clock=lambda: now)
    ctx = SimpleNamespace(cancel_event=Event())
    calls = []
    hit, lag, partial = True, 0, False

    def feed(runner, symbol, options, cancelled, deadline, mode, day):
        assert mode == "intraday" and day == now.date()
        calls.append((symbol, len(options)))
        for _ in options:
            yield {
                "spot": 4,
                "quote_time": (now - timedelta(seconds=lag)).isoformat(),
                "observed_at": now.isoformat(),
                "status": "ok",
                "omitted": [],
                "rows": [
                    {
                        "strategy": "collar",
                        "name": "领口",
                        "tested": 1,
                        "comparable": 1,
                        "eligible": 2 if partial else 1,
                        "quote_note": "123 09:49:58（相对ETF -2秒，买一/卖一 1/2张）",
                        "meets": hit,
                        "expiry": "2027-01-27",
                        "sold": 4.1,
                        "bought": 3.9,
                        "codes": ["123", "456"],
                        "n": 1,
                        "debit": 30.0,
                        "limit": 31.0 if hit else 29.0,
                        "cost": 12.0,
                        "stress": -8200.0,
                        "upside_cost": 720.0,
                    }
                ],
            }

    monkeypatch.setattr(option_watch, "batch", feed)
    for i, symbol in enumerate(["510300", "510300", "588000"]):
        option = {
            "symbol": symbol,
            "operation": "protect",
            "strategy": "collar",
            "locked": 50000,
            "params": {"exposure": 200000, "shock": 0.10, "loss": 0.05},
        }
        owner, chat = ("other", "room") if i == 1 else ("alice", "chat")
        args = {
            "action": "create",
            "kind": "option",
            "option": option,
            "policy": "edge",
            "cooldown_seconds": 90,
            "report": report,
        }
        answer = api.preview(owner, chat, "p" + str(i), args)
        token = answer["data"]["confirmation_token"]
        assert api.activate(owner, chat, "p" + str(i), token)
        assert (
            api.confirm(
                owner,
                chat,
                "c" + str(i),
                {"confirmation_token": token},
                "确认估值规则 " + token,
            )["state"]
            == "committed"
        )
    assert trigger._evaluate({"cached_only": True}, ctx).status == "succeeded"
    assert not calls
    with pytest.raises(ValueError, match="期权"):
        normalize_spec(trigger.store.active()[0]["spec"])

    def tick():
        payload = {"collection_slot": now.replace(second=0).isoformat()}
        assert trigger._evaluate(payload, ctx).status == "succeeded"
        return trigger.store.actions("alice")

    now += timedelta(minutes=1)
    actions = tick()
    assert sorted(calls) == [("510300", 1), ("588000", 1)]
    assert len(actions) == 2 and actions[0]["run_id"] == actions[1]["run_id"]
    run = runtime.store.get(actions[0]["run_id"])
    assert run["job_id"] == "reports." + report
    saved = run["payload"]["config_snapshot"]
    with trigger.store.transaction() as db:
        db.execute(
            "UPDATE execution_runs SET status='running' WHERE id=?", (run["id"],)
        )
    assert binding_status(saved, run_id=run["id"]) == "allowed"
    summary = valuation_summary(saved)
    assert "510300" in summary and "588000" in summary and "09:50" in summary
    assert "领口" in summary and "8200.00" in summary
    assert "相对ETF -2秒" in summary

    # A real slot change, not a new option timer. Stale miss cannot re-arm the edge.
    for minute, lag, hit, partial, expected in [
        (10, 1201, False, False, 2),
        (15, 0, True, False, 2),
        (20, 125, False, True, 2),
        (25, 0, True, False, 2),
        (30, 1200, False, False, 2),
        (50, 1200, False, False, 2),
        (55, 0, True, True, 4),
    ]:
        now = now.replace(hour=14, minute=minute)
        cfg["scheduler"]["run_time"] = now.strftime("%H:%M")
        trigger.config = cfg
        assert len(tick()) == expected
        for result in trigger.evaluator.last_outcomes:
            if lag > 1200:
                assert "stale_option" in result["reasons"]
            elif minute == 30:
                # Within the window but older than the 14:25 observation.
                assert "out_of_order_quote" in result["reasons"]
            else:
                assert result["truth"] == str(hit).lower()
                assert ("partial_coverage" in result["reasons"]) == partial
    assert valuation_summary(saved) == summary


def test_option_partial_coverage_and_empty_book():
    req = {"operation": "value", "strategy": "bear_call", "params": {}}
    item = {"status": "no_solution", "candidate": None, "evaluated": 3, "priced": [{}]}
    hit, summary, partial = option_watch._decision(item, req)
    assert not hit and partial and "1/3" in summary
    with pytest.raises(ValueError, match="incomplete"):
        option_watch._decision(dict(item, priced=[]), req)
    req.update(operation="protect", strategy="collar")
    row = {"strategy": "collar", "meets": False, "tested": 0}
    item = {"status": "ok", "rows": [row], "omitted": ["123"]}
    with pytest.raises(ValueError, match="incomplete"):
        option_watch._decision(item, req)
    row.update(tested=1)
    assert option_watch._decision(item, req)[2]
