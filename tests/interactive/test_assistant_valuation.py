"""Exercise Pi discovery, actual bridge and authenticated turn bindings."""

import hashlib
import json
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
from src.valuation import VERSION, Rejected
from src.valuation.contracts import ARTIFACTS, validate_request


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
        bot.research.query_stock_fundamentals.return_value = {}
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
    bot.valuation.snapshots.publish(
        scope,
        "run",
        "fixed",
        "fixed",
        {
            "product": "stock",
            "symbol": "601318.SS",
            "producer_version": VERSION,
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
        value=json.loads((folder / "envelope.json").read_bytes())["price"],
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


def _preview(bot):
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
                        "arguments": json.dumps(PREVIEW),
                    },
                }
            ],
        },
        {"role": "assistant", "content": "模型虚构已发送。"},
    ]
    bot.handle("chat", "sender", "601318 悲观和基准 7% 到了告诉我", "preview")
    assert bot.trigger_store.list("sender") == []
    with bot.store.connection() as db:
        return db.execute("SELECT * FROM valuation_proposals").fetchone()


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
