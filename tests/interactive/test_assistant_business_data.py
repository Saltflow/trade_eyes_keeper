"""Business reads use authenticated adapters and the existing Pi tool loop."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.core.execution import ExecutionRuntime, ExecutionStore
from src.interactive.assistant.data_tools import DATA_GUIDE
from src.interactive.assistant.harness import ConversationHarness
from src.interactive.assistant.service import FeishuAssistant
from src.interactive.assistant.store import ProposalStore
from src.triggers.snapshots import capture_report_snapshot


@pytest.fixture
def business_bot(tmp_path):
    active = []

    def create(capabilities=frozenset({"personal"})):
        root = tmp_path / str(len(active))
        root.mkdir()
        runtime = ExecutionRuntime(ExecutionStore(root / "assistant.sqlite3"))
        bot = FeishuAssistant(
            {"storage": {"data_dir": str(root / "data")}, "stocks": ["01339"]},
            Mock(return_value=(True, "ok")),
            project_root=root,
            client=Mock(),
            configuration=Mock(),
            research=Mock(),
            store=ProposalStore(runtime.store.path),
            execution_runtime=runtime,
            start_workers=False,
            capabilities=capabilities,
        )
        bot.harness.run = Mock(return_value="已说明查询范围。")
        active.append((bot, runtime))
        return bot

    yield create
    for bot, runtime in active:
        bot.stop()
        runtime.stop(timeout=3)


@pytest.mark.parametrize("capabilities", [{"personal"}, {"triggers"}, {"research"}, None])
def test_business_tools_are_available_in_each_capability_scope(
    business_bot, capabilities
):
    bot = business_bot(capabilities)
    names = {tool["function"]["name"] for tool in bot.tool_schema()}
    assert {"data_find", "data_read"} <= names


@pytest.mark.parametrize("text", ["你好", "查一下公开业务数据"])
def test_each_conversation_includes_business_reading_guide(business_bot, text):
    bot = business_bot()
    bot.handle("chat", "owner", text, "guide")
    messages = bot.harness.run.call_args.args[0]
    assert DATA_GUIDE in messages[0]["content"]


def test_personal_read_binds_identity_and_retains_only_authenticated_positions(
    business_bot,
):
    bot = business_bot()
    context = {
        "sender": "owner", "chat": "chat",
        "id": bot.store.begin_turn("chat", "owner", "private-read", "读取个人数据"),
    }
    bot._turn_context.current = context
    bot.personal.invoke = Mock(return_value={
        "positions": [{"code": "01339", "quantity": 100}],
        "owner": "private-identity", "chat_id": "private-chat",
    })
    result = bot.call_tool("chat", "owner", "data_read", {
        "data_id": "personal:status",
    })
    bot.personal.invoke.assert_called_once_with("owner", "chat", "status", {}, context)
    assert result["items"][0]["positions"][0]["quantity"] == 100
    assert "private-identity" not in json.dumps(result)
    assert "private-chat" not in json.dumps(result)
    for chat, owner in (("other-chat", "owner"), ("chat", "other-owner")):
        with pytest.raises(PermissionError, match="认证"):
            bot.call_tool(chat, owner, "data_read", {"data_id": "personal:status"})
    with pytest.raises(TypeError):
        bot.call_tool("chat", "owner", "data_find", {"owner": "other-owner"})


def test_research_only_capability_cannot_read_personal_monitor(business_bot):
    bot = business_bot({"research"})
    with pytest.raises(PermissionError, match="个人数据"):
        bot.call_tool("chat", "owner", "data_read", {"data_id": "personal:status"})


def test_report_execution_reads_respect_snapshot_owner_and_chat(business_bot):
    bot = business_bot()
    runs = {}
    for name, binding in (
        ("public", None),
        ("own", {"owner": "owner", "chat_id": "chat"}),
        ("foreign_owner", {"owner": "other", "chat_id": "chat"}),
        ("foreign_chat", {"owner": "owner", "chat_id": "other"}),
    ):
        snapshot = {"email": {"password": "must-never-leak"}}
        if binding:
            snapshot["_trigger_context"] = binding
        runs[name] = bot.execution_runtime.store.submit(
            "reports.daily", {"config_snapshot": snapshot}, source="test",
        )
    found = bot.call_tool("chat", "owner", "data_find", {"domain": "executions"})
    ids = {item["data_id"] for item in found["items"]}
    assert ids == {"report_run:" + runs[name] for name in ("own",)}
    for name in ("own",):
        result = bot.call_tool("chat", "owner", "data_read", {
            "data_id": "report_run:" + runs[name],
        })
        assert result["items"][0]["run_id"] == runs[name]
        assert "config_snapshot" not in json.dumps(result)
        assert "must-never-leak" not in json.dumps(result)
    for name in ("public", "foreign_owner", "foreign_chat"):
        with pytest.raises(PermissionError):
            bot.call_tool("chat", "owner", "data_read", {
                "data_id": "report_run:" + runs[name],
            })


def _tool_call(name, arguments):
    return {"role": "assistant", "content": "", "tool_calls": [{
        "id": "call-" + name,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }]}


def test_natural_dividend_question_checks_all_rows_without_model_or_mutation(business_bot,monkeypatch):
    from src.interactive.assistant import dividend_calendar as dates

    bot=business_bot()
    today=datetime.now(dates.ZONE).date().isoformat()
    entry={"code":"01339","ex_date":"2020-01-01","payment_date":today,"currency":"USD","cash_per_share":0.117,"source":"hk_dividend_schedule"}
    capture_report_snapshot(bot._fundamental_config, {
        "created_at":datetime.now(timezone.utc).isoformat(),
        "dividend_schedule":{"events":[dict(entry,payment_date="2020-01-02")]*300+[entry],"as_of":today},
    },"daily")
    fetch=Mock(return_value=([entry],True))
    monkeypatch.setattr(dates,"_fetch",fetch)
    old=bot.call_tool("chat","owner","data_read",{"data_id":"dividend:public","limit":1})
    assert old["upcoming"]["scanned"]==301
    assert old["upcoming"]["events"][0]["date"]==today
    fetch.assert_not_called()
    bot.handle("chat","owner","下次监控标的分红状态变更是啥时候？","dates-a")
    fetch.assert_called_once()
    body=bot.send_message.call_args.args[1]
    assert "今天" in body and "01339" in body and "0.117 USD" in body
    assert "report_snapshot" not in body
    bot.harness.run.assert_not_called()
    assert not bot.trigger_store.list("owner")


def test_real_pi_reads_public_dividend_then_creates_once_daily_rule(
    business_bot, real_pi_bridge
):
    bot = business_bot()
    capture_report_snapshot(bot._fundamental_config, {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "dividend_schedule": {
            "events": [{"code": "01339", "payment_date": "2026-11-06",
                        "source": "fixture_public_schedule"}],
            "monitored_symbols": ["01339"],
            "complete": False,
            "coverage": "fixture_not_live_data",
        },
    }, "daily")
    actual = ConversationHarness(
        bot.client, bot.settings, Path(__file__).resolve().parents[2], bot._stop,
    )
    actual.node_executable = os.environ.get("FEISHU_PI_TEST_NODE")
    bot.harness.run = actual.run

    def read_after_find(messages, _tools, **_kwargs):
        assert "dividend:public" in json.dumps(messages, ensure_ascii=False)
        return _tool_call("data_read", {"data_id": "dividend:public"})

    def create_after_read(messages, _tools, **_kwargs):
        assert "2026-11-06" in json.dumps(messages, ensure_ascii=False)
        return _tool_call("trigger_manage", {"action": "create", "spec": {
            "label": "监控池下一次公开派息日",
            "event": {"kind": "dividend.next_payment"},
            "actions": [{"kind": "daily"}],
        }})

    replies = iter([
        _tool_call("data_find", {"domain": "dividends"}),
        read_after_find, create_after_read,
        {"role": "assistant", "content": "已按公开派息日创建完整日报触发器。"},
    ])

    def complete(messages, tools, **kwargs):
        reply = next(replies)
        return reply(messages, tools, **kwargs) if callable(reply) else reply

    bot.client.complete.side_effect = complete
    bot.handle("chat", "owner", "监控池下一笔公开派息日触发完整日报", "pi-dividend")
    rules = bot.trigger_store.list("owner")
    assert len(rules) == 1
    spec = rules[0]["spec"]
    assert spec["event"]["kind"] == "dividend.next_payment"
    assert spec["match_policy"] == "once"
    assert spec["actions"][0]["kind"] == "daily"
    assert spec["actions"][0]["payload"]["chat_id"] == "chat"
    assert bot.execution_runtime.store.list_runs(job_id="reports.daily") == []
    assert bot.client.complete.call_count == 4
    assert "已保存触发器 1" in bot.send_message.call_args.args[1]
    assert actual._process is None


@pytest.mark.parametrize("profile", [{"repository"}, {"personal"}, {"research"}, set(), None])
def test_capability_answer_matches_actual_callable_tools(business_bot, profile):
    bot = business_bot(profile)
    result = bot.call_tool("chat", "owner", "project_capabilities", {})
    listed = {row["name"] for rows in result["groups"].values() for row in rows if row["available"]}
    actual = {tool["function"]["name"] for tool in bot.tool_schema()}
    assert listed == actual
    assert len(result["groups"]) == 6
    assert {"XBorder 估值", "资料与归档"} <= result["groups"].keys()
    assert not any(name.startswith("research_pipeline_") for name in listed)
    assert listed.isdisjoint({
        "prepare_research", "query_research_data", "query_stock_fundamentals",
        "fetch_stock_fundamentals", "fetch_web_source", "search_web",
        "calculate_gordon_ke_sensitivity", "research_catalog",
    })
    assert ("search_repository" in actual) == (profile is None or bool({"repository", "research"} & profile))
    if profile == {"repository"}:
        assert "prepare_research" not in actual
        assert "propose_configuration" not in actual
        with pytest.raises(ValueError, match="未开放"):
            bot.call_tool("chat", "owner", "prepare_research", {})
    with pytest.raises(ValueError, match="未开放"):
        bot.call_tool("chat", "owner", "unregistered_action", {})


def test_legacy_research_permission_no_longer_allows_local_research(business_bot):
    bot = business_bot({"research"})
    for name in (
        "prepare_research",
        "research_pipeline_prepare",
        "fetch_stock_fundamentals",
        "query_stock_fundamentals",
        "calculate_gordon_ke_sensitivity",
        "fetch_web_source",
        "search_web",
    ):
        with pytest.raises(ValueError, match="未开放"):
            bot.call_tool("chat", "owner", name, {})
    task_schema = next(
        tool["function"] for tool in bot.tool_schema()
        if tool["function"]["name"] == "query_tasks"
    )
    assert "research" not in task_schema["parameters"]["properties"]["source"]["enum"]
    with pytest.raises(ValueError):
        bot.call_tool("chat", "owner", "query_tasks", {"source": "research"})


def test_project_status_does_not_treat_stale_or_missing_heartbeat_as_live(business_bot):
    bot = business_bot(None)
    result = bot.call_tool("chat", "owner", "project_status", {})
    assert result["ready"] is False
    assert result["coverage_gaps"]
    with pytest.raises(ValueError):
        bot.call_tool("chat", "owner", "project_status", {"path": "/etc/passwd"})


def test_actual_tool_queries_keep_report_failure_and_proposal_relationship(business_bot, monkeypatch):
    bot = business_bot(None)
    path = bot.root / "config/config.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text("stocks: ['01339']\n", encoding="utf-8")
    monkeypatch.setattr(bot.execution_runtime, "start_if_unowned", lambda: False)
    preview = bot.call_tool("chat", "owner", "report_request", {"kind": "daily"})
    action = preview["proposal_ids"][0]
    with pytest.raises(ValueError):
        bot._control("chat", "other", "确认", action)
    bot._control("chat", "owner", "确认", action)
    proposal = bot.call_tool("chat", "owner", "query_tasks", {"action_id": action})
    run_id = proposal["result"]["run_id"]
    receipt = {"deliveries": {"email": {"status": "failed", "reason": "smtp_rejected", "recipient": "private@example.com"}, "feishu": {"status": "sent"}}}
    with bot.execution_runtime.store.connection() as db:
        db.execute("UPDATE execution_runs SET status='failed',stage='delivery',reason='delivery_failed',result=? WHERE id=?", (json.dumps(receipt), run_id))
    result = bot.call_tool("chat", "owner", "report_get", {"run_id": run_id})
    assert result["stage"] == "delivery"
    assert result["result"]["deliveries"]["email"]["status"] == "failed"
    assert "private@example" not in json.dumps(result)
    tasks = bot.call_tool("chat", "owner", "query_tasks", {"source": "reports"})
    assert tasks["sources"]["reports"]["items"][0]["run_id"] == run_id
    with pytest.raises(PermissionError):
        bot.call_tool("chat", "other", "report_get", {"run_id": run_id})
    assert not bot.call_tool("chat", "other", "query_tasks", {"source": "reports"})["sources"]["reports"]["items"]


def test_task_source_failures_do_not_hide_proposals_and_expiry_is_read_only(business_bot, monkeypatch):
    bot = business_bot(None)
    item = bot.store.create("config", "chat", "owner", {}, ttl=-1)
    monkeypatch.setattr(bot, "_report_tools_for", Mock(side_effect=OSError("queue unavailable")))
    page = bot.call_tool("chat", "owner", "query_tasks", {"source": "proposals"})
    assert page["sources"]["proposals"]["items"][0]["status"] == "expired"
    assert bot.store.get(item["id"], "chat", "owner")["status"] == "previewing"
    page = bot.call_tool("chat", "owner", "query_tasks", {})
    assert page["sources"]["proposals"]["status"] == "ok"
    assert page["sources"]["reports"]["status"] == "failed"


def test_body_search_records_real_citation_ranges(business_bot):
    bot = business_bot(None)
    path = bot.root / "reports" / "evidence.md"
    path.parent.mkdir()
    path.write_text("# 会计口径\n政策变更的原始依据\n", encoding="utf-8")
    bot._turn_context.current = {"sender": "owner", "chat": "chat", "id": bot.store.begin_turn("chat", "owner", "citation-test", "查口径")}
    found = bot.call_tool("chat", "owner", "data_search", {"query": "政策变更"})
    row = found["results"][0]
    citation = f"{row['path']}:L{row['start_line']}-L{row['end_line']}"
    assert not bot._citation_errors(citation)
    assert bot._turn_context.current["sources"]


def test_direct_official_check_and_calendar_fallback(business_bot, monkeypatch):
    from src.interactive.assistant import dividend_calendar, official_lookup

    bot = business_bot()
    monkeypatch.setattr(dividend_calendar, "_fetch", lambda *args: ([], False))

    def provider(self, codes, start, end, **kwargs):
        assert codes == ["01339"] and kwargs["source_recheck"]
        return {"01339": {
            "source": "hkex", "available": True, "coverage_start": start,
            "coverage_end": end, "items": [
                {"date": end, "stock_code": "01339", "title": "股息公告 Dividend",
                 "url": "https://www.hkexnews.hk/test.pdf"},
                {"date": end, "stock_code": "01339", "title": "第三季度报告",
                 "url": "https://hkexnews.hk.other.invalid/abc.pdf"},
            ],
        }}

    monkeypatch.setattr(official_lookup.AnnouncementFetcher,
                        "fetch_announcements_status", provider)
    for i, text in enumerate(("01339有没有最新公告", "01339最近要派息吗", "01339三季报披露了吗")):
        bot.handle("chat", "owner", text, "lookup-" + str(i))
        body = bot.send_message.call_args.args[1]
        assert "港交所" in body and "other.invalid" not in body
        assert ("第三季度报告" in body) == (i != 1)
        assert ("hkexnews.hk/test.pdf" in body) == (i != 2)
        assert ("暂不能断定" in body) == (i == 1)
    bot.harness.run.assert_not_called()
    assert not bot.trigger_store.list("owner")
    with pytest.raises(ValueError):
        bot.call_tool("chat", "owner", "data_read", {"data_id": "official:all:NVDA"})


def test_recheck_scopes_and_source_error(monkeypatch):
    from src.interactive.assistant import official_lookup as official

    cfg = {"stocks": ["NVDA", "09999", "C38U-SI"]}
    assert official.query("你确定？", "NVDA 最新公告", cfg, {}) == "official:all:NVDA"
    assert official.query("C38U.SI 最近派息吗", "", cfg, {}) == "dividend:upcoming:C38U-SI"
    for text in ("NVDA 公告提醒我", "NVDA 09999 公告", "NVDA估值", "别查09999公告"):
        assert official.query(text, "", cfg, {}) is None
    monkeypatch.setattr(official.AnnouncementFetcher, "fetch_announcements_status",
                        Mock(side_effect=TimeoutError("secret")))
    reply = official.lookup(cfg, "09999", datetime.now(timezone.utc), lambda: False)
    text = official.render(official.select(reply, "all"))
    assert "未取得完整" in text and "secret" not in text
