"""Exercise Pi discovery, actual bridge and authenticated turn bindings."""

import json
import sys
from unittest.mock import Mock

import pytest

from src.interactive.assistant.service import FeishuAssistant
from src.interactive.assistant.settings import AssistantSettings
from src.interactive.assistant.store import ProposalStore
from src.interactive.assistant.valuation_tools import _authorize, schema
from src.valuation import Rejected
from src.valuation.contracts import validate_request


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
        (True, None, True),
    ],
)
def test_discovery(make_bot, enabled, capabilities, available):
    bot = make_bot(enabled, capabilities)
    tools = bot.tool_schema()
    assert len(tools) <= 64
    assert (schema() in tools) == available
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
