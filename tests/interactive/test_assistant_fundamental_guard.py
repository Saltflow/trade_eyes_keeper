"""Unavailable XBorder tools cannot be replaced by local investment research."""

from unittest.mock import Mock

import pytest

from src.interactive.assistant.service import FeishuAssistant
from src.interactive.assistant.store import ProposalStore


@pytest.fixture
def assistant(tmp_path):
    bot = FeishuAssistant(
        {"interactive": {"feishu": {"assistant": {"enabled": True}}}},
        Mock(return_value=(True, "ok")),
        project_root=tmp_path,
        configuration=Mock(),
        research=Mock(),
        client=Mock(),
        store=ProposalStore(tmp_path / "assistant.sqlite3"),
        start_workers=False,
    )
    bot.harness.run = Mock(return_value="本轮资料仍有缺口，不能据此判断买入。")
    yield bot
    bot.stop()


@pytest.mark.parametrize(
    "question",
    [
        "600036的ROIC和正常化盈利怎么样",
        "查看价投候选池",
        "fundamental 600036",
        "600036的 FCF yield，直接判断值得买吗",
        "600036 implied Ke 和安全边际",
        "600036正常化盈利缺数据也猜一下",
        "600036值得买吗",
        "600036估值是多少",
        "美的合理价是多少",
        "AAPL fair value",
        "推荐便宜股票",
    ],
)
def test_disabled_xborder_does_not_fall_back_to_local_valuation(
    assistant, question
):
    assistant.handle("chat", "owner", question)
    assistant.harness.run.assert_called_once()
    policy = assistant.harness.run.call_args.kwargs["require_retrieval"]
    assert (policy() if callable(policy) else policy) is True
    prompt = str(assistant.harness.run.call_args.args[0])
    assert "投研计算归 XBorder" in prompt
    assert "不能自行推算" in prompt
    assert "valuation_get" not in {
        tool["function"]["name"] for tool in assistant.tool_schema()
    }
    assistant.research.query_stock_fundamentals.assert_not_called()
    reply = assistant.send_message.call_args.args[1]
    assert reply == "本轮资料仍有缺口，不能据此判断买入。"
    assert "价投研究已退役；查询仅返回历史" not in reply


def test_followup_retains_question_and_owner_scoped_research_context(assistant):
    assistant.handle("chat", "owner", "600036的ROIC如何")
    assistant.handle("chat", "owner", "那继续看看")
    args = assistant.harness.run.call_args
    policy = args.kwargs["require_retrieval"]
    assert (policy() if callable(policy) else policy) is True
    assert any(m.get("content") == "600036的ROIC如何" for m in args.args[0])
    assistant.handle("chat", "other-owner", "那继续看看")
    messages = assistant.harness.run.call_args.args[0]
    assert not any(m.get("content") == "600036的ROIC如何" for m in messages)


@pytest.mark.parametrize("question", ["你好", "谢谢", "回测600036", "把日报改成每周"])
def test_chat_and_proposals_still_use_existing_confirmation_path(assistant, question):
    assistant.handle("chat", "owner", question)
    assistant.harness.run.assert_called_once()
    assistant.configuration.apply.assert_not_called()
    assert assistant.store.recent("chat", "owner") == []
    assistant.research.run.assert_not_called()


def test_clear_context_does_not_restore_old_research_topic(assistant):
    assistant.handle("chat", "owner", "600036的ROIC")
    assistant.handle("chat", "owner", "清空对话")
    assistant.handle("chat", "owner", "那继续看看")
    messages = assistant.harness.run.call_args.args[0]
    assert not any(m.get("content") == "600036的ROIC" for m in messages)
