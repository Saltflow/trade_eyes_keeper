"""Frozen 601318 package, controlled observations, real trigger and report outbox."""

import json
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
import yaml

from src.core import report_execution
from src.core.execution import ExecutionRuntime, ExecutionStore, RunResult
from src.notification.valuation_context import valuation_summary
from src.triggers.delivery import TriggerChatNotifier, binding_status
from src.triggers.facts import FactSnapshot, FactValue, load_trigger_facts
from src.triggers.runtime import TriggerRuntime
from src.triggers.store import TriggerStore
from src.valuation.snapshots import Snapshots
from src.valuation.triggers import ValuationTriggers, _scope

FIELD = "quotes.601318.last"
BASE = 154.5181729824904
LOW = 81.61820130527218


@pytest.fixture
def rig(tmp_path, monkeypatch, now, runner, receipt, package):
    for channel in ("NOTIFICATIONS", "EMAIL", "FEISHU", "TELEGRAM"):
        monkeypatch.delenv("SKIP_" + channel, raising=False)
    stocks = yaml.safe_load(Path("config/config.yaml").read_text(encoding="utf8"))[
        "stocks"
    ]
    cfg = {
        "storage": {"data_dir": str(tmp_path)},
        "stocks": stocks,
        "notification": {"feishu": {"enabled": True}, "email": {"enabled": True}},
    }
    runtime = ExecutionRuntime(ExecutionStore(report_execution.runtime_path(cfg)))
    r = SimpleNamespace(
        now=now, price=BASE + 1, config=cfg, runtime=runtime, runner=runner
    )
    trigger = r.trigger = TriggerRuntime(cfg, runtime, clock=lambda: r.now)
    r.store = trigger.store
    monkeypatch.setattr("src.valuation.snapshots.utcnow", lambda: now)
    snapshots = Snapshots(runtime.store, runner.root)
    shutil.copytree(package, runner.root / "fixed")
    snapshots.publish(
        _scope("alice", "chat", "get"),
        "run",
        "fixed",
        runner.fingerprint(),
        receipt,
        lambda: None,
    )
    monkeypatch.setattr(runner, "export", Mock(side_effect=AssertionError))
    jobs = SimpleNamespace(snapshots=snapshots, runner=runner)
    r.args = {
        "action": "create",
        "kind": "stock_price",
        "lines": [
            {"snapshot_id": "fixed", "scenarios": ["low", "base"], "hurdle": 0.07}
        ],
    }

    def quote(value, **changes):
        fields = {
            "security": "601318",
            "value": value,
            "source": "fixture",
            "as_of": r.now,
            "observed_at": r.now,
            "status": "available",
            "currency": "CNY",
        }
        return FactSnapshot(r.now, r.now, {FIELD: FactValue(**{**fields, **changes})})

    r.quote = quote
    r.api = ValuationTriggers(
        r.store,
        jobs,
        lambda: cfg,
        clock=lambda: r.now,
        fact_loader=lambda *a, **kw: quote(r.price),
    )

    def preview(args=None, activate=True):
        p = r.api.preview("alice", "chat", "preview", args or r.args)
        assert p["state"] == "requires_confirmation", p
        token = p["data"]["confirmation_token"]
        if activate:
            assert r.api.activate("alice", "chat", "preview", token)
        return p, token

    r.preview = preview

    def confirm(token, owner="alice", chat="chat", msg="confirm", text=None):
        return r.api.confirm(
            owner,
            chat,
            msg,
            {"confirmation_token": token},
            text or "确认估值规则 " + token,
        )

    r.confirm = confirm

    def commit(args=None):
        response = confirm(preview(args)[1])
        assert response["state"] == "committed", response
        return response["data"]

    r.commit = commit

    def tick(price, seconds=1, **changes):
        r.now += timedelta(seconds=seconds)
        return trigger.evaluator.evaluate(quote(price, **changes), now=r.now)

    r.tick = tick
    yield r
    runner.export.assert_not_called()


@pytest.mark.parametrize("immediate", [True, False])
def test_two_lines_one_verified_full_pool_brief(rig, monkeypatch, immediate):
    r = rig
    if immediate:
        r.price = LOW
    proposal, token = r.preview()
    assert bool(proposal["warnings"]) == immediate
    lines = proposal["data"]["rules"]
    assert [x["condition"]["value"] for x in lines] == [LOW, BASE]
    assert all("number" not in x for x in lines)
    receipt = r.confirm(token)
    assert receipt["state"] == "committed", receipt
    rules = receipt["data"]["rules"]
    assert [x["number"] for x in rules] == [1, 2]
    assert all(
        x["expires_at"] == (r.now + timedelta(days=90)).isoformat() for x in rules
    )
    assert all(("occurrence_id" in x) == immediate for x in rules)
    if not immediate:
        assert len(r.tick(LOW)) == 2
    assert not r.tick(LOW)
    assert r.confirm(token) == receipt
    observed = []

    def report(payload, ctx):
        config = payload["config_snapshot"]
        assert binding_status(config, run_id=ctx.run_id) == "allowed"
        assert config["stocks"] == r.config["stocks"]
        assert payload["kind"] == "brief"
        observed.append(valuation_summary(config))
        # Offline layout replay. Unknown pool prices are deliberately left blank.
        frame = pd.DataFrame(
            [
                {"stock_code": str(code), "quote_status": "unavailable"}
                for code in config["stocks"]
            ]
        )
        session = SimpleNamespace(get_all_dataframe=lambda: frame)
        card = TriggerChatNotifier(config)._prepare_brief_report(session, {})
        elements = card["card"]["body"]["elements"]
        assert elements[0]["content"].startswith("估值价格线命中")
        assert len(elements[1]["rows"]) == len(config["stocks"])
        assert "601318.SS" in elements[0]["content"]
        config["_trigger_context"]["valuation_hits"][0]["condition"]["value"] = 1
        assert binding_status(config, run_id=ctx.run_id) == "invalid"
        return RunResult(
            "partial",
            "email_failed",
            deliveries={"email": {"status": "failed"}, "feishu": {"status": "sent"}},
        )

    monkeypatch.setattr(report_execution, "_report_handler", report)
    r.trigger._submit_pending(r.config)
    actions = r.store.actions("alice")
    assert len(actions) == 2 and actions[0]["run_id"] == actions[1]["run_id"]
    r.runtime.start()
    try:
        run = r.runtime.wait(actions[0]["run_id"], timeout=10)
        assert run["status"] == "partial", run
        r.trigger.reconcile()
    finally:
        r.runtime.stop(drain=True)
    assert len(observed) == 1
    for value in (
        "#1",
        "#2",
        str(LOW),
        str(BASE),
        "悲观",
        "基准",
        "7%",
        "2026-12-11",
        "中国平安",
    ):
        assert value in observed[0]
    assert all(
        a["result"]["deliveries"]["email"]["status"] == "failed"
        for a in r.store.actions("alice")
    )
    assert not r.tick(LOW) and len(r.store.actions("alice")) == 2


def test_independent_once_restart_and_ordinary_rule(rig, monkeypatch):
    r = rig
    r.commit()
    monkeypatch.setattr(r.runner, "fingerprint", Mock(side_effect=AssertionError))
    assert [a["number"] for a in r.tick(BASE)] == [2]
    r.trigger.evaluator.store = TriggerStore(r.store.path)
    assert not r.tick(LOW + 0.00001)
    assert [a["number"] for a in r.tick(LOW)] == [1]
    spec = r.store.get("alice", 1)["spec"]
    assert spec["actions"] == [{"kind": "brief", "payload": {"chat_id": "chat"}}]
    assert set(spec["condition"]) == {"field", "op", "value", "quantifier"}
    ordinary = r.store.create("alice", spec, "plain")
    assert ordinary["number"] == 3
    for mutate in [
        lambda: r.store.pause("alice", 1),
        lambda: r.store.resume("alice", 1),
        lambda: r.store.update("alice", 1, {}, 1),
        lambda: r.store.remove("alice", [3, 1]),
    ]:
        with pytest.raises(ValueError, match="估值"):
            mutate()
    assert r.store.get("alice", 3)["state"] == "active"


def test_edge_unknown_and_cooldown_never_backfill(rig):
    r = rig
    r.args.update(policy="edge", cooldown_seconds=10, report="daily")
    r.commit()
    assert r.tick(BASE)[0]["kind"] == "daily"
    for invalid in (
        {"status": "stale"},
        {"as_of": r.now + timedelta(days=1)},
        {"security": "601319"},
        {"currency": "USD"},
        {"suspended": True},
        {"as_of": r.now - timedelta(hours=1)},
        {"as_of": None},
    ):
        assert not r.tick(BASE + 1, **invalid)
        assert r.store.evaluation_state("alice", 2)["last_truth"] == "true"
    assert not r.tick(BASE + 1)
    assert not r.tick(BASE)
    assert r.trigger.evaluator.last_outcomes[-1]["reasons"] == ["cooldown"]
    assert not r.tick(BASE, seconds=20)
    assert not r.tick(BASE + 1)
    assert len(r.tick(BASE)) == 1
    assert not r.tick(LOW, comparable=False)
    assert all(x["state"] == "paused" for x in r.store.list("alice", True))


def test_expiry_clock_pause_and_resume_refused(rig):
    r = rig
    group = r.commit()["group_id"]
    r.now += timedelta(days=90)
    assert r.trigger._has_unseen_due(r.store.active(), r.now)
    assert not r.trigger.evaluator.evaluate(r.quote(LOW), now=r.now, check_prices=False)
    assert not r.store.active()
    assert (
        r.api.preview("alice", "chat", "m", {"action": "resume", "group_id": group})[
            "error"
        ]["code"]
        == "rule_conflict"
    )


def test_pause_resume_renew_replace_remove(rig):
    r = rig
    group = r.commit()["group_id"]

    def op(action, **kwargs):
        return r.commit({**kwargs, "action": action, "group_id": group})

    _, stale = r.preview({"action": "remove", "group_id": group})
    op("pause")
    assert not r.tick(LOW)
    assert r.confirm(stale)["error"]["code"] == "preview_changed"
    op("resume")
    assert len(r.tick(BASE)) == 1
    renew = op("renew", kind="stock_price", lines=r.args["lines"])
    assert renew["rules"][1]["status"] == "consumed"
    assert not r.tick(BASE)
    replace = op("replace", kind="stock_price", lines=r.args["lines"])
    assert replace["revision"] == 5
    assert len(r.tick(BASE)) == 1
    op("remove")
    assert not r.store.active()


def test_token_scope_replay_expiry_and_price_change(rig):
    r = rig
    _, token = r.preview(activate=False)
    assert r.confirm(token)["state"] == "denied"
    assert not r.api.activate("alice", "other", "preview", token)
    assert r.api.activate("alice", "chat", "preview", token)
    assert not r.api.activate("alice", "chat", "preview", token)
    for kw in (
        {"owner": "mallory"},
        {"chat": "other"},
        {"msg": "preview"},
        {"text": "不要确认估值规则 " + token},
        {"text": "确认估值规则 " + token + "。"},
    ):
        assert r.confirm(token, **kw)["state"] == "denied"
    r.price = BASE
    assert r.confirm(token)["error"]["code"] == "preview_changed"
    r.price = BASE + 1
    assert r.confirm(token)["state"] == "expired"
    _, token = r.preview()
    r.now += timedelta(minutes=15)
    assert r.confirm(token)["state"] == "expired"
    assert not r.store.active()
    _, token = r.preview()
    r.config["notification"]["telegram"] = {"enabled": True, "chat_id": "other"}
    assert r.confirm(token)["error"]["code"] == "preview_changed"
    assert not r.store.active()


def test_atomic_commit_and_concurrent_replay(rig, monkeypatch):
    r = rig
    r.price = LOW
    _, token = r.preview()
    original = r.store._insert

    def fail_second(*args):
        row = original(*args)
        if row["number"] == 2:
            raise sqlite3.OperationalError
        return row

    monkeypatch.setattr(r.store, "_insert", fail_second)
    assert r.confirm(token)["error"]["code"] == "commit_failed"
    assert not r.store.active() and not r.store.actions("alice")
    monkeypatch.setattr(r.store, "_insert", original)
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(r.confirm, [token, token]))
    assert replies[0] == replies[1] and replies[0]["state"] == "committed"
    assert len(r.store.active()) == len(r.store.actions("alice")) == 2


def test_admission_rejects_extra_fields_missing_scenarios_and_mutation(rig):
    r = rig
    line = r.args["lines"][0]
    for change in (
        {"value": 1},
        {"owner": "bob"},
        {"chat_id": "other"},
        {"cooldown_seconds": 5},
        {"report": "optimize"},
        {"kind": "oil_price"},
        {"valid_days": 1.0},
        {"lines": [{**line, "threshold": 1}]},
        {"lines": [{**line, "hurdle": False}]},
        {"lines": [{**line, "hurdle": 0.071}]},
        {"lines": [{**line, "snapshot_id": "../fixed"}]},
        {"lines": [line, {**line, "scenarios": ["base"]}]},
    ):
        assert (
            r.api.preview("alice", "chat", "p", {**r.args, **change})["state"]
            == "failed"
        )
    assert r.api.preview("mallory", "chat", "m", r.args)["state"] == "failed"
    _, token = r.preview()
    (r.runner.root / "fixed" / "envelope.json").write_bytes(b"{}")
    assert r.confirm(token)["error"]["code"] == "hash_mismatch"
    assert not r.store.active()


def test_missing_unknown_then_real_fact_path_split(rig):
    r = rig
    r.config["stocks"] = []
    r.price = None
    assert (
        r.api.preview("alice", "chat", "p", r.args)["error"]["code"]
        == "quote_unavailable"
    )
    r.config["stocks"] = ["601318"]
    data = r.commit()
    assert data["rules"][0]["satisfied"] is None
    assert not r.store.actions("alice")

    def load(**extra):
        return load_trigger_facts(
            {FIELD},
            r.config,
            as_of=r.now,
            clock=lambda: r.now,
            providers={
                "quote": lambda code: {
                    "stock_code": code,
                    "source": "tencent",
                    "last": LOW,
                    "quote_time": r.now.isoformat(),
                    **extra,
                },
                "market_session": lambda code, as_of: SimpleNamespace(
                    is_open=lambda dt: True
                ),
            },
        )

    for extra in ({"currency": "USD"}, {"stock_code": "601319"}, {"suspended": True}):
        assert not r.trigger.evaluator.evaluate(load(**extra), now=r.now)
    assert not r.trigger.evaluator.evaluate(load(split=True), now=r.now)
    assert not r.store.active()


def test_admission_gaps_reject_entire_group(rig, monkeypatch):
    r = rig
    api = r.api
    provider = api.jobs.snapshots
    real = provider.by_id(
        _scope("alice", "chat", "p"), "fixed", r.runner.fingerprint(), r.now
    )
    for failure, change in (
        ("threshold_unusable", {"scenarios": {}}),
        ("threshold_unusable", {"gaps": ["not_comparable"]}),
        ("identity_mismatch", {"currency": "USD"}),
        ("scenario_missing", {"scenarios": {"base": real["scenarios"]["base"]}}),
        ("scenario_missing", {"gaps": ["low:not_comparable"]}),
    ):
        monkeypatch.setattr(provider, "by_id", Mock(return_value={**real, **change}))
        assert api.preview("alice", "chat", "p", r.args)["error"]["code"] == failure
    monkeypatch.setattr(provider, "by_id", Mock(return_value=real))
    for unusable in (None, 0, -1):
        real["scenarios"]["base"]["hurdle_prices_quote"]["0.07"] = unusable
        assert (
            api.preview("alice", "chat", "p", r.args)["error"]["code"]
            == "threshold_unusable"
        )
    with r.store._connection() as db:
        assert not db.execute("SELECT 1 FROM valuation_proposals").fetchone()


def test_proven_quote_missing_at_confirm_and_first_good_sample(rig):
    r = rig
    r.price = LOW
    _, token = r.preview()
    r.price = None
    receipt = r.confirm(token)
    assert receipt["state"] == "committed"
    assert all(rule["satisfied"] is None for rule in receipt["data"]["rules"])
    assert not r.store.actions("alice")
    assert len(r.tick(LOW)) == 2


def test_three_daily_slot_and_ordinary_reports_are_separate(rig):
    r = rig
    r.config["scheduler"] = {"data_collection_mode": "three_daily", "run_time": "09:50"}
    rules = r.commit()["rules"]
    assert rules[0]["sampling"]["slots"][0]["time"] == "09:50"
    # A delayed trade from before the previous valid observation cannot rewind it.
    assert not r.tick(LOW, status="sampled", as_of=r.now - timedelta(minutes=10))
    assert r.trigger.evaluator.last_outcomes[0]["reasons"] == ["out_of_order_quote"]
    r.now = r.now.replace(minute=50, second=0)
    r.store.create("alice", r.store.get("alice", 1)["spec"], "regular", now=r.now)
    slot = r.now.isoformat()
    r.now += timedelta(seconds=1)
    snapshot = r.quote(LOW, status="sampled", as_of=r.now - timedelta(minutes=10))
    assert (
        len(r.trigger.evaluator.evaluate(snapshot, now=r.now, collection_slot=slot))
        == 3
    )
    r.trigger._submit_pending(r.config)
    actions = sorted(r.store.actions("alice"), key=lambda a: a["number"])
    first, second, regular = [a["run_id"] for a in actions]
    assert first == second != regular
    for run_id, count in [(first, 2), (regular, 0)]:
        binding = r.runtime.store.get(run_id)["payload"]["config_snapshot"][
            "_trigger_context"
        ]
        assert len(binding.get("valuation_hits", [])) == count
        if not count:
            assert "valuation_hits" not in binding


def test_changed_audience_before_submission_cannot_receive(rig):
    r = rig
    r.price = LOW
    r.commit()
    r.config["email"] = {"receiver_email": "other@example.invalid"}
    r.trigger._submit_pending(r.config)
    actions = r.store.actions("alice")
    assert len(actions) == 2
    assert all(
        a["reason"] == "valuation_audience_changed" and not a["run_id"] for a in actions
    )
    assert not r.tick(LOW)


def test_snapshot_ttl_is_not_rule_expiry(rig):
    r = rig
    r.commit()
    r.now += timedelta(hours=24)
    assert (
        r.api.preview("alice", "chat", "p", r.args)["error"]["code"]
        == "snapshot_unavailable"
    )
    assert len(r.tick(LOW)) == 2


def test_pause_revokes_pending_without_rearming_consumed_once(rig):
    r = rig
    r.price = LOW
    group = r.commit()["group_id"]
    r.commit({"action": "pause", "group_id": group})
    assert all(a["state"] == "cancelled" for a in r.store.actions("alice"))
    r.commit({"action": "resume", "group_id": group})
    assert not r.tick(LOW)
    assert len(r.store.actions("alice")) == 2


def test_source_job_id_stays_attached_to_original_export(jobs, runner, now):
    scope = _scope("alice", "chat", "get")
    args = {"op": "get", "symbols": ["601318"], "refresh": False, "product": "stock"}
    response = jobs.query(scope, "request", args, "get")
    sid = response["data"]["items"][0]["snapshot_id"]
    jobs.query(scope, "second", args, "get-again")
    view = jobs.snapshots.by_id(scope, sid, runner.fingerprint(), now)
    with jobs.store.connection() as db:
        job = db.execute("SELECT id FROM valuation_jobs WHERE message='get'").fetchone()
    assert view["job_id"] == job["id"]


def test_worker_rechecks_current_audience_and_frozen_line(rig, tmp_path, monkeypatch):
    # Compare the two temporary YAML audiences even after another test loaded .env.
    monkeypatch.delenv("EMAIL_RECEIVER", raising=False)
    r = rig
    r.price = LOW
    r.commit()
    profile = tmp_path / "config.yaml"
    r.trigger.config_path = profile
    r.trigger._submit_pending(r.config)
    run_id = r.store.actions("alice")[0]["run_id"]
    payload = r.runtime.store.get(run_id)["payload"]
    with r.store.transaction() as db:
        db.execute("UPDATE execution_runs SET status='running' WHERE id=?", (run_id,))
    request, output = tmp_path / "request.json", tmp_path / "result.json"
    request.write_text(json.dumps(payload), encoding="utf8")
    application = Mock()
    application.run_brief_report.return_value = RunResult("succeeded", "offline")
    monkeypatch.setattr(report_execution, "get_build_info", dict)
    config = payload["config_snapshot"]
    assert binding_status(config, run_id=run_id) == "allowed"
    changed = {**r.config, "email": {"receiver_email": "other@example.invalid"}}
    profile.write_text(yaml.safe_dump(changed), encoding="utf8")
    report_execution.run_report_worker(
        "brief", request, output, application=application
    )
    assert json.loads(output.read_bytes())["reason"] == "trigger_revoked"
    application.run_brief_report.assert_not_called()
    profile.write_text(yaml.safe_dump(r.config), encoding="utf8")
    report_execution.run_report_worker(
        "brief", request, output, application=application
    )
    application.run_brief_report.assert_called_once()
    with r.store.transaction() as db:
        db.execute(
            "UPDATE valuation_lines SET rule=json_set(rule,'$.condition.value',1) "
            "WHERE number=2"
        )
    assert binding_status(config, run_id=run_id) == "invalid"
