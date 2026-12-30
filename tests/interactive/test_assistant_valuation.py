"""Exercise Pi discovery, actual bridge and authenticated turn bindings."""

import hashlib
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.interactive.assistant.service import FeishuAssistant
from src.interactive.assistant.settings import AssistantSettings
from src.interactive.assistant.store import ProposalStore
from src.interactive.assistant.valuation_tools import _authorize, schema
from src.interactive.feishu_handler import handle_feishu_message
from src.interactive.ingress import DurableIngress
from src.interactive.valuation_confirmation import TOKEN
from src.triggers.facts import FactSnapshot, FactValue
from src.valuation import Rejected
from src.valuation.contracts import ARTIFACTS, validate_request
from tests.valuation.fund_fixture import unpack
from tests.valuation.reference_fixture import copy_reference, receipt_data


@pytest.fixture
def make_bot(tmp_path):
    bots = []

    def make(enabled=True, capabilities=None):
        root = tmp_path / str(len(bots))
        root.mkdir()
        bot = FeishuAssistant(
            {
                "interactive": {
                    "feishu": {
                        "assistant": {
                            "enabled": True,
                            "valuation": {
                                "enabled": enabled,
                                "engine": str(root),
                                "python": sys.executable,
                            },
                        }
                    }
                }
            },
            Mock(return_value=(True, "ok")),
            client=Mock(),
            research=Mock(),
            project_root=root,
            store=ProposalStore(root / "host.sqlite3"),
            capabilities=capabilities,
            start_workers=False,
        )
        bots.append(bot)
        return bot

    yield make
    for bot in bots:
        bot.stop()


@pytest.mark.parametrize(
    ("enabled", "capabilities", "available"),
    [
        (False, None, False),
        (True, {"repository"}, False),
        (True, {"personal", "triggers"}, False),
        (True, {"research"}, True),
        (True, {"research", "triggers"}, True),
        (True, None, True),
    ],
)
def test_discovery(make_bot, enabled, capabilities, available):
    bot = make_bot(enabled, capabilities)
    tools = bot.tool_schema()
    assert len(tools) <= 64
    assert (schema() in tools) == available
    names = {t["function"]["name"] for t in tools}
    for name in ("valuation_trigger_preview", "valuation_trigger_confirm"):
        assert (name in names) == (available and capabilities != {"research"})
        if name in names:
            assert bot.call_tool("chat", "sender", name, {})["state"] == "denied"
    assert bot.execution_runtime.is_registered("valuation") == available
    assert not (bot.root / "valuation").exists()
    if available:
        for op in ("get", "status", "cancel"):
            assert (
                bot.call_tool("chat", "sender", "valuation_get", {"op": op})["state"]
                == "denied"
            )
    else:
        with pytest.raises(ValueError):
            bot.call_tool("chat", "sender", "valuation_get", {})
    assert ("valuation_assumption" in names) == available
    if available:
        assert (
            bot.call_tool("chat", "sender", "valuation_assumption", {})["state"]
            == "denied"
        )
    assert ("valuation_report" in names) == available
    if available:
        assert (
            bot.call_tool("chat", "sender", "valuation_report", {})["state"] == "denied"
        )
    else:
        with pytest.raises(ValueError):
            bot.call_tool("chat", "sender", "valuation_report", {})


def test_config():
    with pytest.raises(ValueError):
        AssistantSettings(
            valuation={"enabled": True, "engine": "relative", "python": "py"}
        )


@pytest.mark.parametrize(
    ("text", "args"),
    [
        ("601318 估值", {"symbols": ["BRK-B"]}),
        ("BRKB 估值", {"symbols": ["BRK-B"]}),
        ("601318 估值", {"symbols": ["601318"], "refresh": True}),
        ("不要刷新 601318 估值", {"symbols": ["601318"], "refresh": True}),
        ("601318 估值任务状态", {"symbols": ["601318"]}),
        ("行情 601318", {"symbols": ["601318"]}),
        ("市场情绪悲观，601318 有什么新闻", {"symbols": ["601318"]}),
        ("601318 乐观吗", {"symbols": ["601318"]}),
        (
            "查询 601318 601319 601320 601321 601322 601323 估值",
            {"symbols": ["601318"]},
        ),
        ("取消别的任务", {"op": "cancel", "job_id": "abc"}),
        ("不要取消 abc", {"op": "cancel", "job_id": "abc"}),
    ],
)
def test_no_inferred_authority(text, args):
    with pytest.raises(Rejected):
        _authorize(validate_request({"op": "get", **args}), text)


def test_bridge(make_bot, real_pi_bridge):
    bot = make_bot()

    def turn(message, text, args):
        bot.client.complete.side_effect = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": "p1-" + message,
                        "function": {
                            "name": "valuation_get",
                            "arguments": json.dumps(args),
                        },
                    }
                ],
            },
            {"role": "assistant", "content": "按工具回执说明状态。"},
        ]
        bot.handle("chat", "sender", text, message)
        messages = bot.client.complete.call_args.args[0]
        return json.loads(
            next(
                m["content"]
                for m in messages
                if m.get("tool_call_id") == "p1-" + message
            )
        )

    candidate = turn("one", "查 BRKB 估值", {"op": "get", "symbols": ["BRKB"]})
    assert candidate["state"] == "needs_clarification"
    assert candidate["data"]["choices"] == ["BRK-B"]
    denied = turn("two", "查 BRKB 估值", {"op": "get", "symbols": ["BRK-B"]})
    assert denied["state"] == "denied"
    job = turn("three", "查 BRK.B 估值", {"op": "get", "symbols": ["BRK-B"]})
    assert job["state"] == "queued"
    key = job["job_id"]
    assert (
        turn("four", "估值任务状态 " + key, {"op": "status", "job_id": key})["state"]
        == "queued"
    )
    assert (
        turn("five", "取消估值任务 " + key, {"op": "cancel", "job_id": key})["state"]
        == "cancelled"
    )
    assert len(bot.execution_runtime.store.list()) == 1
    assert not (bot.root / "valuation").exists()


def test_live_context_mismatch_and_bypass(make_bot):
    bot = make_bot()

    def harness(*args, **kwargs):
        for chat, sender in (("other", "sender"), ("chat", "other")):
            assert (
                bot.call_tool(
                    chat, sender, "valuation_get", {"op": "get", "symbols": ["601318"]}
                )["state"]
                == "denied"
            )
        for name in ("report_request", "trigger_manage", "bot_command"):
            with pytest.raises(ValueError, match="估值查询"):
                bot.call_tool("chat", "sender", name, {})
        return "已拒绝"

    bot.harness.run = harness
    bot.handle("chat", "sender", "查询 601318 估值", "one")
    assert bot.store.recent_turns("chat", "sender")[0]["status"] == "completed"
    assert not bot.execution_runtime.store.list()


PREVIEW = {
    "action": "create",
    "kind": "stock_price",
    "lines": [{"snapshot_id": "fixed", "scenarios": ["low", "base"], "hurdle": 0.07}],
}


@pytest.fixture
def valuation_bot(make_bot, monkeypatch, real_pi_bridge):
    bot = make_bot()
    now = datetime(2026, 12, 13, 1, tzinfo=timezone.utc)
    monkeypatch.setattr("src.valuation.snapshots.utcnow", lambda: now)
    monkeypatch.delenv("SKIP_NOTIFICATIONS", raising=False)
    monkeypatch.delenv("SKIP_FEISHU", raising=False)
    service = bot.valuation_triggers
    service.clock = lambda: now
    service.config = lambda: {"notification": {"feishu": {"enabled": True}}}
    bot.trigger_changed = Mock()
    bot.valuation.runner.fingerprint = Mock(return_value="fixed")
    bot.valuation.runner.export = Mock(side_effect=AssertionError("unexpected export"))
    folder = shutil.copytree(
        Path(__file__).parents[1] / "valuation" / "fixtures",
        bot.valuation.snapshots.root / "fixed",
    )
    for file in folder.iterdir():
        file.write_bytes(file.read_bytes().replace(b"\r\n", b"\n"))
    scope = hashlib.sha256(
        json.dumps(["feishu", "chat", "sender"]).encode()
    ).hexdigest()
    env = json.loads((folder / "envelope.json").read_bytes())
    bot.valuation.snapshots.publish(
        scope,
        "run",
        "fixed",
        "fixed",
        {
            "product": "stock",
            "symbol": "601318.SS",
            "producer_version": env["producer_version"],
            "artifacts": ARTIFACTS,
            "warnings": [],
            "message": None,
            "error_code": None,
            "published": True,
            "status": "ok",
        },
        lambda: None,
    )
    quote = FactValue(
        value=env["price"],
        status="available",
        as_of=now,
        observed_at=now,
        security="601318",
        currency="CNY",
        source="fixture",
    )
    service.load = Mock(
        return_value=FactSnapshot(now, now, {"quotes.601318.last": quote})
    )
    return bot


def _preview(bot, args=PREVIEW, text="601318 悲观和基准 7% 到了告诉我"):
    bot.client.complete.side_effect = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "type": "function",
                    "id": "p2-preview",
                    "function": {
                        "name": "valuation_trigger_preview",
                        "arguments": json.dumps(args),
                    },
                }
            ],
        },
        {"role": "assistant", "content": "模型虚构已发送。"},
    ]
    bot.handle("chat", "sender", text, "preview")
    assert bot.trigger_store.list("sender") == []
    with bot.store.connection() as db:
        return db.execute("SELECT * FROM valuation_proposals").fetchone()


def test_fund_pi_cannot_offer_stock_trigger(valuation_bot, monkeypatch):
    bot = valuation_bot
    now = datetime(2026, 12, 13, 15, tzinfo=timezone.utc)
    monkeypatch.setattr("src.valuation.snapshots.utcnow", lambda: now)
    bot.valuation_triggers.clock = lambda: now
    receipt = unpack(bot.valuation.snapshots.root / "fund", "508091")
    scope = hashlib.sha256(
        json.dumps(["feishu", "chat", "sender"]).encode()
    ).hexdigest()
    bot.valuation.snapshots.publish(
        scope, "fund-run", "fund", "fixed", receipt, lambda: None
    )
    args = dict(
        PREVIEW, lines=[{"snapshot_id": "fund", "scenarios": ["base"], "rate": 0.07}]
    )
    assert _preview(bot, args, "508091 REIT 估值基准 7% 到了告诉我") is None
    answer = bot.send_message.call_args.args[1]
    assert "基金估值不支持挂线" in answer and "模型虚构" not in answer
    bot.valuation.runner.export.assert_not_called()


def test_fund_pi_query_and_markdown_preview(valuation_bot, monkeypatch):
    bot = valuation_bot
    now = datetime(2026, 12, 13, 15, tzinfo=timezone.utc)
    for module in ("jobs", "snapshots", "artifacts", "reports"):
        monkeypatch.setattr(f"src.valuation.{module}.utcnow", lambda: now)
    receipt = unpack(bot.valuation.snapshots.root / "etf", "159655.SZ")
    scope = hashlib.sha256(
        json.dumps(["feishu", "chat", "sender"]).encode()
    ).hexdigest()
    bot.valuation.snapshots.publish(
        scope, "etf-run", "etf", "fixed", receipt, lambda: None
    )
    bot.valuation.reports.transport = Mock()

    def call(name, **args):
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": name,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ],
        }

    bot.execution_runtime.start()
    try:
        bot.client.complete.side_effect = [
            call("valuation_get", op="get", symbols=["159655"], product="etf"),
            call("valuation_report", op="prepare", snapshot_id="etf"),
            {"role": "assistant", "content": "模型虚构已发送。"},
        ]
        bot.handle("chat", "sender", "查询 159655 ETF 估值并生成报告", "fund-query")
        messages = bot.client.complete.call_args_list[1].args[0]
        reply = json.loads(
            next(
                m["content"]
                for m in messages
                if m.get("tool_call_id") == "valuation_get"
            )
        )
        item = reply["data"]["items"][0]
        assert item["cache_hit"] and item["fund"]["reference"] is False
        assert item["snapshot_id"] == "etf" and item["trigger_supported"] is False
        preview = bot.send_message.call_args_list[0].args[1]
        assert (
            "尚未发送" in preview and "report.md" in preview and "不支持挂线" in preview
        )
        assert "模型虚构" not in preview
        bot.valuation.runner.export.assert_not_called()
        bot.valuation.reports.transport.assert_not_called()
    finally:
        bot.execution_runtime.stop(timeout=4)


@pytest.mark.parametrize("conflict", [True, False])
def test_reference_pi_original_rates_and_confirm(valuation_bot, monkeypatch, conflict):
    bot = valuation_bot
    now = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("src.valuation.snapshots.utcnow", lambda: now)
    service = bot.valuation_triggers
    service.clock = lambda: now
    copy_reference(bot.valuation.snapshots.root / "brk")
    scope = hashlib.sha256(
        json.dumps(["feishu", "chat", "sender"]).encode()
    ).hexdigest()
    bot.valuation.snapshots.publish(
        scope, "reference-run", "brk", "fixed", receipt_data(), lambda: None
    )
    service.config = lambda: {
        "stocks": ["BRK-B"],
        "notification": {"feishu": {"enabled": True}},
    }
    args = {
        "action": "create",
        "kind": "stock_price",
        "lines": [
            {"snapshot_id": "brk", "scenarios": ["low"], "rate": 0.09},
            {"snapshot_id": "brk", "scenarios": ["base"], "rate": 0.07},
        ],
    }
    if conflict:
        assert _preview(bot, args, "BRK.B 悲观和基准 7% 到了告诉我") is None
        answer = bot.send_message.call_args.args[1]
        assert "悲观=9%、基准=7%、乐观=5%" in answer and "模型虚构" not in answer
        return
    assert _preview(bot, args, "BRK.B 估值悲观 9% 和基准 7% 到了告诉我")["expires"]
    preview, command = [c.args[1] for c in bot.send_message.call_args_list]
    assert "B 级参考估值、非完整内在价值" in preview and "拒算条件" in preview
    bot.handle("chat", "sender", command, "confirm-brk")
    answer = bot.send_message.call_args.args[1]
    assert answer.startswith("B 级参考估值、非完整内在价值")
    assert "悲观 折现率 9%" in answer and "基准 折现率 7%" in answer


def test_oil_pi_preview_and_confirm(valuation_bot):
    from src.data.oil_prices import oil_fact

    bot = valuation_bot
    source = Path(__file__).parents[1] / "valuation/oil/yahoo.json"
    meta = json.loads(source.read_bytes())["brent"]["meta"]
    now = datetime.fromtimestamp(meta["regularMarketTime"], timezone.utc)
    bot.valuation_triggers.clock = lambda: now
    chart = {"chart": {"error": None, "result": [{"meta": meta}]}}
    fact = oil_fact("brent", {}, chart, now)
    bot.valuation_triggers.load.return_value = FactSnapshot(now, now, {fact.path: fact})
    args = {
        "kind": "oil_price",
        "action": "create",
        "oil": {
            "symbol": "00883",
            "series_id": "brent",
            "benchmark": "Brent",
            "op": "lte",
            "value": 50,
            "unit": "USD/bbl",
            "on_hit": "default_model",
        },
    }
    assert _preview(bot, args, "等 Brent 跌到50再按默认模型估值00883")["expires"]
    preview, command = [c.args[1] for c in bot.send_message.call_args_list]
    for fragment in ("BZ=F", "brent", "未满足", "83.04", "默认模型", "90 天"):
        assert fragment in preview
    bot.handle("chat", "sender", command, "confirm")
    assert "已提交" in bot.send_message.call_args.args[1]
    assert (
        bot.trigger_store.get("sender", 1)["valuation_binding"]["series"]["symbol"]
        == "BZ=F"
    )
    assert not bot.trigger_store.actions("sender")
    bot.valuation.runner.export.assert_not_called()


def _event(text, message_id="confirm"):
    return {
        "header": {"event_type": "im.message.receive_v1"},
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "sender"}},
            "message": {
                "chat_id": "chat",
                "chat_type": "p2p",
                "message_type": "text",
                "message_id": message_id,
                "content": json.dumps({"text": text}),
            },
        },
    }


def test_pi_preview_then_authenticated_ingress_commit(valuation_bot):
    bot = valuation_bot
    assert _preview(bot)["expires"]
    preview, command = [c.args[1] for c in bot.send_message.call_args_list]
    assert "模型虚构" not in preview and "立即命中" in preview
    for value in ("中国平安", "601318.SS", "81.61820130527218", "154.5181729824904"):
        assert value in preview
    token = TOKEN.search(command)[0]
    assert command == "确认估值规则 " + token
    assert token not in str(bot.client.complete.call_args_list)
    ingress = DurableIngress(bot.store.path, "app", {"chat"})
    ingress.accept(_event(command))
    assert token not in ingress.pending()[0]["payload"]
    app = Mock()
    app.access.accept.return_value = "accepted"
    app.get_assistant.return_value = bot
    ingress.dispatch(app, handle_feishu_message)
    run = bot.execution_runtime.store.list()[0]
    assert token not in str(run)
    bot._execute_turn(run["payload"], Mock())
    receipt = bot.send_message.call_args.args[1]
    assert "#1" in receipt and "#2" in receipt
    assert "已登记命中" in receipt
    assert bot.client.complete.call_count == 2
    assert len(bot.trigger_store.actions("sender")) == 2
    bot.trigger_changed.assert_called_once()
    bot.handle("chat", "sender", command, "repeat")
    assert bot.send_message.call_args.args[1] == receipt
    assert len(bot.trigger_store.actions("sender")) == 2
    bot.valuation.runner.export.assert_not_called()
    with bot.store.connection() as db:
        assert token not in "\n".join(db.iterdump())
    for chat, visible in (("chat", True), ("other", False)):
        tools = bot._trigger_tools_for(chat, "sender")
        listing = tools.execute({"action": "list", "state": "all"})
        assert bool(listing["data"]["triggers"]) == visible
        detail = tools.execute({"action": "get", "number": 1})
        assert (detail["status"] == "ok") == visible
        assert "sender" not in str(detail)
    for action in ("pause", "resume", "remove"):
        reply = tools.execute({"action": action, "number": 1})
        assert reply["status"] == "needs_clarification"


@pytest.mark.parametrize("fail_at", [1, 2])
def test_failed_preview_never_activates_token(valuation_bot, fail_at):
    bot = valuation_bot
    bot.send_message.side_effect = [(True, "")] * (fail_at - 1) + [(False, "")]
    assert _preview(bot)["expires"] is None
    assert bot.send_message.call_count == fail_at


def test_confirmation_rejects_quotations_negation_and_forged_digest(valuation_bot):
    bot = valuation_bot
    row = _preview(bot)
    command = bot.send_message.call_args.args[1]
    for index, text in enumerate(
        (f"“{command}”", f"不要{command}", command + " 立刻", command + "\n发送")
    ):
        bot.handle("chat", "sender", text, str(index))
    ingress = DurableIngress(bot.store.path, "app", {"chat"})
    for key, value in (("parent_id", "quoted"), ("message_type", "post")):
        body = _event(command, key)
        body["event"]["message"][key] = value
        body["_valuation_digest"] = row["digest"]
        ingress.accept(body)
    assert len(ingress.pending()) == 2
    assert all("_valuation_digest" not in row["payload"] for row in ingress.pending())
    bot.personal.route_allowed = lambda chat: False
    bot.handle("chat", "sender", command, "revoked")
    assert bot.trigger_store.list("sender") == []
    bot.trigger_changed.assert_not_called()


@pytest.mark.parametrize("enabled", [False, True])
def test_no_valuation_fallback_or_auto_confirmation(make_bot, enabled):
    bot = make_bot(enabled)
    calls = []

    def harness(messages, tools, invoke, *args, **kwargs):
        if enabled and not calls:
            reply = invoke(
                "valuation_trigger_confirm", {"confirmation_token": "vt_" + "0" * 32}
            )
            assert reply["state"] == "denied"
        for name in ("trigger_manage", "report_request", "bot_command"):
            with pytest.raises(ValueError, match="估值查询"):
                invoke(name, {"action": "create"})
        calls.append(1)
        return "已拒绝"

    bot.harness.run = harness
    bot.handle("chat", "sender", "悲观和基准 7% 到了告诉我", "query")
    bot.handle("chat", "sender", "按这个价格发简报", "followup")
    assert len(calls) == 2
    assert bot.trigger_store.list("sender") == []


@pytest.mark.parametrize(
    ("text", "value", "allowed"),
    [
        ("601318 跌到 1234 告诉我", 1234, True),
        ("601318 < 105000 发日报", 105000, True),
        ("601318 < 49 发日报", 49, True),
        ("601318 < 601318 发日报", 601318, True),
        ("601318 合适了告诉我", 601318, False),
        ("601318 跌 7% 发日报", 7, False),
        ("601318 到了告诉我", "100", False),
        ("601318 到了告诉我", True, False),
    ],
)
@pytest.mark.parametrize("key", ["field", "path"])
def test_direct_price_source(text, value, allowed, key):
    condition = {"all": [{key: "quotes.601318.last", "op": "lt", "value": value}]}
    if allowed:
        FeishuAssistant._trigger_numeric_values(condition, text, Mock())
    else:
        with pytest.raises(ValueError, match="直接提供价格"):
            FeishuAssistant._trigger_numeric_values(condition, text, Mock())


def test_pi_report_confirmation_and_immutable_history(valuation_bot, monkeypatch):
    bot = valuation_bot
    now = datetime(2026, 12, 13, 1, tzinfo=timezone.utc)
    for module in ("artifacts", "reports"):
        monkeypatch.setattr(f"src.valuation.{module}.utcnow", lambda: now)

    def render(view, folder, *args):
        for name in ("report.html", "report.pdf", "scenario.png", "preview.png"):
            (folder / name).write_bytes(name.encode())

    monkeypatch.setattr("src.valuation.renderer.render", render)
    delivery = Mock(return_value={"status": "delivered", "message_id": "om"})
    bot.valuation.reports.transport = delivery
    bot.execution_runtime.start()
    try:
        bot.client.complete.side_effect = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": "p3-preview",
                        "function": {
                            "name": "valuation_report",
                            "arguments": json.dumps(
                                {"op": "prepare", "snapshot_id": "fixed"}
                            ),
                        },
                    }
                ],
            },
            {"role": "assistant", "content": "模型虚构已发送。"},
        ]
        bot.handle("chat", "sender", "601318 生成估值报告", "preview")
        messages = [c.args[1] for c in bot.send_message.call_args_list]
        assert "尚未发送" in messages[0], messages
        assert "SHA256" not in messages[0] and "快照 " not in messages[0]
        assert "report.pdf" in messages[0]
        token = TOKEN.search(messages[-1])[0]
        command = "确认发送估值报告 " + token
        assert messages[-1] == command
        assert token not in str(bot.client.complete.call_args_list)
        assert [c.args[1] for c in delivery.call_args_list] == ["preview.png"]
        bot.handle("chat", "other", command, "wrong")
        bot.handle("chat", "sender", "不要" + command, "negated")
        assert delivery.call_count == 1
        bot.handle("chat", "sender", command, "yes")
        assert "全部送达" in bot.send_message.call_args.args[1]
        assert [c.args[1] for c in delivery.call_args_list] == [
            "preview.png",
            "summary",
            "scenario.png",
            "report.pdf",
        ]
        bot.handle("chat", "sender", command, "repeat")
        assert delivery.call_count == 4
        assert token not in str(bot.execution_runtime.store.list())
        bot.valuation.runner.export.assert_not_called()
    finally:
        bot.execution_runtime.stop(timeout=4)


OIL = {
    "op": "evaluate",
    "symbol": "00883",
    "overrides": [
        {
            "field": "realized_oil_price_usd_bbl",
            "value": 50,
            "unit": "USD/bbl",
            "period": "explicit_forecast",
            "scenarios": ["low", "base", "high"],
        }
    ],
}


def _oil_turn(bot, message, text, args, sender="sender"):
    name = "valuation_assumption" if "overrides" in args else "valuation_get"
    bot.client.complete.side_effect = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "type": "function",
                    "id": message,
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ],
        },
        {"role": "assistant", "content": "按工具回执说明状态。"},
    ]
    bot.handle("chat", sender, text, message)
    messages = bot.client.complete.call_args.args[0]
    return json.loads(
        next(m["content"] for m in messages if m.get("tool_call_id") == message)
    )


def test_assumption_bridge(make_bot, real_pi_bridge, monkeypatch):
    bot = make_bot()
    check = Mock(return_value="f4b0c06a44113ed7")
    monkeypatch.setattr(bot.valuation.runner, "check_capabilities", check)
    ambiguous = _oil_turn(bot, "oil-a", "油价50的时候告诉我00883的估值", OIL)
    assert ambiguous["state"] == "needs_clarification"
    check.assert_not_called()
    prepared = _oil_turn(
        bot,
        "oil-b",
        "00883 只保存配方，公司实现油价 50 美元/桶",
        dict(OIL, op="prepare_profile"),
    )
    assert prepared["state"] == "ready"
    assert "effective_overrides" not in prepared["data"]
    assert not bot.execution_runtime.store.list()
    queued = _oil_turn(
        bot, "oil-c", "现在按公司实现油价 50 USD/bbl 试算 00883 估值", OIL
    )
    assert queued["state"] == "queued"
    assert prepared["data"]["profile_hash"] == queued["data"]["profile_hash"]
    assert len(bot.execution_runtime.store.list()) == 1


def test_duplicate_assumption_key_before_pi(monkeypatch):
    from contextlib import nullcontext

    from src.interactive.assistant.client import (
        AssistantAPIError,
        DeepSeekAssistantClient,
    )

    client = DeepSeekAssistantClient({"llm": {"api_key": "test"}}, AssistantSettings())
    response = Mock(status_code=200)
    monkeypatch.setattr(client, "_model_response", lambda *_: nullcontext(response))
    fn = {"name": "valuation_assumption", "arguments": json.dumps(OIL)}
    calls = [{"function": fn, "type": "function", "id": "case"}]
    response.json.return_value = {
        "choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": calls}}]
    }
    assert client.complete([], [])["tool_calls"] == calls
    fn["arguments"] = json.dumps(OIL).replace('"value": 50', '"value": 40, "value": 50')
    with pytest.raises(AssistantAPIError):
        client.complete([], [])


@pytest.mark.skipif(
    not os.getenv("TEK_P4B_PACKAGE"),
    reason="opt-in XBorder engine and real source cache",
)
def test_official_00883(make_bot, real_pi_bridge):
    """Run unmodified export three times. Second owner avoids a hit without --refresh."""
    root = Path(os.environ["TEK_P4B_PACKAGE"])
    bot = make_bot()
    jobs = bot.valuation
    jobs.runner.python = Path(os.environ["TEK_P4B_PYTHON"])
    jobs.runner.engine = root / "engine"
    shutil.copytree(os.environ["TEK_P4B_CACHE"], jobs.runner.root / "cache")
    bot.execution_runtime.start()
    default = {"op": "get", "symbols": ["00883"]}
    evidence = {}
    bundles = []
    for label, text, args, sender in [
        ("default", "查询00883估值", default, "sender"),
        ("fixed", "现在按实现油价50 USD/bbl 试算00883估值", OIL, "sender"),
        ("cached", "查询00883估值", default, "sender"),
        ("again", "查询00883估值", default, "second"),
    ]:
        response = _oil_turn(bot, label, text, args, sender)
        if response["state"] in ("queued", "running"):
            for run in jobs.store.list():
                if run["status"] in ("queued", "running"):
                    jobs.runtime.wait(run["id"], timeout=300)
            response = _oil_turn(
                bot,
                label + "-status",
                "估值任务状态 " + response["job_id"],
                {"op": "status", "job_id": response["job_id"]},
                sender,
            )
        assert response["state"] == "ready", response
        item = response["data"]["items"][0]
        evidence[label] = response
        assert item["cache_hit"] == (label == "cached")
        if label == "cached":
            assert (
                item["snapshot_id"]
                == evidence["default"]["data"]["items"][0]["snapshot_id"]
            )
            continue
        folder = jobs.runner.root / item["snapshot_id"]
        bundles.append(json.loads((folder / "bundle.json").read_bytes()))
        print(
            label,
            item["snapshot_id"],
            item["envelope_sha256"],
            [s["hurdle_prices_quote"]["0.07"] for s in item["scenarios"].values()],
        )
    (jobs.runner.root / "evidence.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf8"
    )
    original, fixed, again = bundles
    assert original["valuations"] == again["valuations"]
    assert (
        len({tuple(sorted(s["sha256"] for s in b["cache_manifest"])) for b in bundles})
        == 1
    )
    assert (
        len(fixed["profile_audit"]["effective_overrides"])
        == 3 * fixed["forecast_years"]
    )
    for record in fixed["profile_audit"]["effective_overrides"]:
        name = record["scenario"]
        i = int(record["raw_ref"].split("/")[-1])
        paths = [
            b["driver_model"]["projections"][name]["bridge"]["operating_path"][i]
            for b in bundles
        ]
        assert paths[0] == paths[2]
        assert paths[0]["price"] == record["original_value"]
        assert paths[1]["price"] == record["effective_value"] == 50
        # The year-end stub can have no remaining production after the
        # volume already sold. Repricing cannot change that period's cash.
        assert paths[0]["production"] == paths[1]["production"] >= 0
        assert paths[0]["oil_delta"] != paths[1]["oil_delta"]
        if paths[0]["production"] == 0:
            assert paths[0]["upstream_cash"] == paths[1]["upstream_cash"] == 0
            assert paths[0]["fcf"] == paths[1]["fcf"]
        else:
            assert (paths[0]["fcf"] - paths[1]["fcf"]) * (
                paths[0]["price"] - paths[1]["price"]
            ) > 0
        assert (
            original["workbench"]["traces"][name]["terminal_pv"]
            != fixed["workbench"]["traces"][name]["terminal_pv"]
        )
