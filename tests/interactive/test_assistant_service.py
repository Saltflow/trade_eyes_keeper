"""Proposal confirmation and owner-scoped conversations after research retirement."""

import json
from unittest.mock import Mock

import pytest

from src.interactive.assistant.service import FeishuAssistant
from src.interactive.assistant.store import ProposalStore


@pytest.fixture
def assistant(tmp_path, real_pi_bridge):
    configuration = Mock()
    configuration.describe.return_value = {
        "fields": [{"key": "stocks", "value": ["600036"]}]
    }
    configuration.propose.return_value = [
        {
            "target": "config/config.yaml",
            "revision": "v1",
            "changes": [{"key": "report.events.announcement_lookback_months", "value": 3}],
            "diff": [{"before": 2, "after": 3}],
            "effect": "下次日报生效",
            "affected_markets": [],
        }
    ]
    configuration.apply.return_value = {"status": "applied", "effect": "下次日报生效"}
    research = Mock()
    client = Mock()
    send = Mock(return_value=(True, "ok"))
    upload = Mock(return_value=(True, "ok"))
    service = FeishuAssistant(
        {
            "interactive": {"feishu": {"assistant": {"enabled": True}}},
            "llm": {"api_key": "very-secret-provider-key"},
        },
        send,
        upload,
        project_root=tmp_path,
        configuration=configuration,
        research=research,
        client=client,
        store=ProposalStore(tmp_path / "assistant.sqlite3"),
        start_workers=False,
    )
    yield service
    service.stop()


def call(name, arguments):
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "tool-1",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    }


def test_project_docs_are_supplied_and_full_turn_is_persisted(assistant):
    (assistant.root / "README.md").write_text(
        "# 项目说明\n公告栏按类型和日期筛选\n", encoding="utf-8"
    )
    assistant.client.complete.return_value = {
        "role": "assistant",
        "content": "按类型筛选，见 README.md:L1-L2。",
    }
    assistant.handle("chat", "owner", "公告栏怎么筛选", "message-1")
    messages = assistant.client.complete.call_args.args[0]
    docs = json.loads(next(m["content"] for m in messages if m["role"] == "tool"))
    assert docs["results"][0]["path"] == "README.md"
    turn = assistant.store.recent_turns("chat", "owner")[0]
    assert turn["message_id"] == "message-1"
    assert turn["question"] == "公告栏怎么筛选"
    assert turn["status"] == "completed"
    assert "README.md" in turn["answer"]
    assert {e["kind"] for e in turn["events"]} >= {
        "document_search",
        "model_request",
        "model_response",
        "reply",
        "delivery",
    }
    assert assistant.store.recent_turns("chat", "other") == []


def test_stock_code_never_runs_automatic_investment_research(assistant):
    assistant.client.complete.side_effect = [
        call("data_search", {"query": "600150"}),
        {"role": "assistant", "content": "已核对归档资料。"},
    ]
    assistant.handle("chat", "owner", "600150 的资料如何查找？")
    assistant.research.query_stock_fundamentals.assert_not_called()
    turn = assistant.store.recent_turns("chat", "owner")[0]
    assert turn["status"] == "completed"
    assert all(e["kind"] != "automatic_stock_lookup" for e in turn["events"])
    assert any(e["kind"] == "tool_result" for e in turn["events"])


def test_research_about_holdings_is_not_replaced_by_status_template(assistant):
    assistant.personal.holdings_query_scope = Mock(return_value={})
    assistant.harness.run = Mock(return_value="研究分析正文，当前资料仍有缺口。")
    assistant.handle("chat", "owner", "分析我的持仓公司估值，需要看财报")
    assistant.personal.holdings_query_scope.assert_not_called()
    assert assistant.harness.run.call_args.kwargs["require_retrieval"]() is True
    assert (
        assistant.send_message.call_args.args[1] == "研究分析正文，当前资料仍有缺口。"
    )


def test_audit_redacts_question_reply_and_tool_events(assistant):
    secret = "very-secret-provider-key"
    assistant.client.complete.side_effect = [
        call("read_configuration", {}),
        {"role": "assistant", "content": "结果 " + secret},
    ]
    assistant.configuration.describe.return_value = {"note": secret}
    assistant.handle("chat", "owner", "测试 " + secret)
    serialized = json.dumps(assistant.store.recent_turns("chat", "owner"))
    assert secret not in serialized
    turn = assistant.store.recent_turns("chat", "owner")[0]
    assert {e["kind"] for e in turn["events"]} >= {"tool_request", "tool_result"}


def test_failed_delivery_keeps_generated_answer(assistant):
    assistant.client.complete.return_value = {
        "role": "assistant",
        "content": "有效回复",
    }
    assistant.send_message.return_value = (False, "platform rejected")
    assistant.handle("chat", "owner", "问题")
    turn = assistant.store.recent_turns("chat", "owner")[0]
    assert turn["status"] == "delivery_failed"
    assert turn["answer"] == "有效回复"
    assert turn["events"][-1]["data"]["ok"] is False


def test_model_failure_is_persisted_with_trace(assistant):
    from src.interactive.assistant.client import AssistantAPIError

    assistant.client.complete.side_effect = AssistantAPIError("服务超时")
    assistant.handle("chat", "owner", "问题")
    turn = assistant.store.recent_turns("chat", "owner")[0]
    assert turn["status"] == "failed"
    assert "服务超时" in turn["error"]
    assert any(e["kind"] == "model_error" for e in turn["events"])


def test_persisted_history_restores_only_owner_and_clear_is_a_barrier(assistant):
    (assistant.root / "README.md").write_text(
        "# 公告栏\n公告栏旧问题与时效性说明。\n", encoding="utf-8"
    )
    assistant.client.complete.return_value = {"role": "assistant", "content": "旧回答"}
    assistant.handle("chat", "owner", "公告栏旧问题")
    assistant._history.clear()
    assistant.client.complete.return_value = {"role": "assistant", "content": "新回答"}
    assistant.handle("chat", "owner", "那时效性呢")
    messages = assistant.client.complete.call_args.args[0]
    assert any(m.get("content") == "公告栏旧问题" for m in messages)
    assistant._history.clear()
    assistant.handle("chat", "other", "时效性")
    assert all(
        m.get("content") != "公告栏旧问题"
        for m in assistant.client.complete.call_args.args[0]
    )
    assistant.handle("chat", "owner", "清空对话")
    assistant._history.clear()
    assistant.handle("chat", "owner", "新话题")
    assert all(
        m.get("content") != "公告栏旧问题"
        for m in assistant.client.complete.call_args.args[0]
    )


def test_submit_receipt_and_queue_share_one_trace(assistant):
    assistant.client.complete.return_value = {"role": "assistant", "content": "答复"}
    assert assistant.submit("chat", "owner", "问题", "one-message")
    assert not assistant.submit("chat", "owner", "问题", "one-message")
    run = assistant.execution_runtime.store.list_runs()[0]
    assistant.execution_runtime.start()
    assert assistant.execution_runtime.wait(run["id"], 10)["status"] == "succeeded"
    turns = assistant.store.recent_turns("chat", "owner")
    assert len(turns) == 1
    assert turns[0]["status"] == "completed"


def test_repository_tool_loop_reads_real_source_and_numbered_evidence(assistant):
    source = assistant.root / "src/example.py"
    source.parent.mkdir()
    source.write_text("def daily_report():\n    return 'scheduled'\n", encoding="utf-8")
    assistant.client.complete.side_effect = [
        call("read_repository_file", {"path": "src/example.py", "line_count": 2}),
        {
            "role": "assistant",
            "content": "入口 daily_report，见 src/example.py:L1-L2。",
        },
    ]
    assistant.handle("chat", "owner", "日报入口是什么")
    request = assistant.client.complete.call_args.args[0]
    assert "L1: def daily_report" in request[-1]["content"]
    turn = assistant.store.recent_turns("chat", "owner")[0]
    assert turn["status"] == "completed"
    assert "src/example.py:L1-L2" in turn["answer"]
    assert any(event["kind"] == "harness_finished" for event in turn["events"])


def test_unseen_citation_is_repaired_before_feishu_reply(assistant):
    (assistant.root / "README.md").write_text("# 项目\n公告筛选\n", encoding="utf-8")
    assistant.client.complete.side_effect = [
        {"role": "assistant", "content": "公告筛选，见 README.md:L52-L54。"},
        {"role": "assistant", "content": "公告筛选，见 README.md:L1-L2。"},
    ]
    assistant.handle("chat", "owner", "公告怎么筛选")
    assert assistant.send_message.call_count == 1
    assert "L52" not in assistant.send_message.call_args.args[1]
    assert "L1-L2" in assistant.send_message.call_args.args[1]
    turn = assistant.store.recent_turns("chat", "owner")[0]
    assert turn["status"] == "completed"
    assert any(event["kind"] == "citation_rejected" for event in turn["events"])


def test_natural_language_change_requires_separate_owner_confirmation(assistant):
    assistant.client.complete.side_effect = [
        call(
            "propose_configuration",
            {
                "changes": [
                    {"key": "report.events.announcement_lookback_months", "value": 3}
                ]
            },
        ),
        {"role": "assistant", "content": "请检查提案并确认。"},
    ]
    assistant.handle("chat", "owner", "把公告查看窗口改为3个月")
    assistant.configuration.apply.assert_not_called()
    item = assistant.store.recent("chat", "owner")[0]
    assert item["status"] == "pending"
    assistant.handle("chat", "outsider", "确认 " + item["id"])
    assistant.configuration.apply.assert_not_called()
    assistant.handle("chat", "owner", "确认 " + item["id"])
    assistant.handle("chat", "owner", "确认 " + item["id"])
    assistant.configuration.apply.assert_called_once()
    assert assistant.store.get(item["id"], "chat", "owner")["status"] == "succeeded"


def test_model_has_no_confirm_tool_and_queries_are_owner_scoped(assistant):
    item = assistant.store.create("config", "chat", "owner", {})
    assistant.store.activate(item["id"])
    for name in ("confirm", "execute", "run_shell"):
        with pytest.raises(ValueError, match="权限"):
            assistant.call_tool("chat", "owner", name, {"action_id": item["id"]})
    with pytest.raises(ValueError):
        assistant.call_tool("chat", "other", "query_tasks", {"action_id": item["id"]})
    assistant.configuration.apply.assert_not_called()


def test_config_runtime_reload_failure_is_not_reported_as_success(assistant):
    assistant.configuration.apply.return_value = {
        "status": "applied_reload_failed",
        "effect": "配置已保存，运行时刷新失败",
        "runtime_refresh_error": "scheduler unavailable",
    }
    item = assistant.store.create("config", "chat", "owner", {})
    assistant.store.activate(item["id"])
    assistant.handle("chat", "owner", "确认 " + item["id"])
    result = assistant.store.get(item["id"], "chat", "owner")
    assert result["status"] == "failed"
    assert result["result"]["status"] == "applied_reload_failed"


@pytest.mark.parametrize("kind", ["research", "research_pipeline_repair"])
def test_legacy_proposals_never_execute_or_upload_artifacts(assistant, tmp_path, kind):
    script = tmp_path / "private.py"
    script.write_text("password=unknown-secret", encoding="utf-8")
    item = assistant.store.create(
        kind, "chat", "owner",
        {"job_dir": str(tmp_path), "preview_files": [str(script)]},
    )
    assistant.store.activate(item["id"])
    with pytest.raises(ValueError):
        assistant._control("chat", "other", "确认", item["id"])
    assistant._control("chat", "owner", "获取", item["id"])
    assistant._control("chat", "owner", "确认", item["id"])
    assert assistant.store.get(item["id"], "chat", "owner")["status"] == "failed"
    assistant.send_file.assert_not_called()
    assistant.research.run.assert_not_called()
    assert "unknown-secret" not in str(assistant.send_message.call_args_list)


def test_cancel_preserves_terminal_states(assistant):
    item = assistant.store.create("config", "chat", "owner", {})
    assistant.store.activate(item["id"])
    assistant._control("chat", "owner", "取消", item["id"])
    assert assistant.store.get(item["id"], "chat", "owner")["status"] == "cancelled"
    with pytest.raises(ValueError):
        assistant._control("chat", "owner", "确认", item["id"])
    assistant.configuration.apply.assert_not_called()


def test_context_does_not_leak_between_senders(assistant):
    assistant.client.complete.return_value = {"role": "assistant", "content": "说明"}
    assistant.handle("chat", "owner", "独有的策略问题")
    assistant.handle("chat", "other", "新的问题")
    request = assistant.client.complete.call_args.args[0]
    assert all("独有的策略问题" not in str(message) for message in request)


@pytest.mark.parametrize("decision", ["确认", "取消"])
def test_announcement_real_config_requires_owner_confirmation(
    tmp_path, decision, real_pi_bridge
):
    from unittest.mock import patch

    import yaml

    from src.core.config_store import ConfigStore
    from src.interactive.assistant.config_tools import ConfigurationTools

    directory = tmp_path / "config"
    directory.mkdir()
    path = directory / "config.yaml"
    path.write_text(
        "stocks: ['600036']\nannouncements:\n  days: 7\n"
        "llm:\n  api_key: isolated-private-secret\n",
        encoding="utf-8",
    )
    (directory / "optimizer_constraints.yaml").write_text("{}", encoding="utf-8")
    original = path.read_bytes()
    configuration = ConfigurationTools(tmp_path)
    client = Mock()
    client.complete.side_effect = [
        call("read_configuration", {"prefix": "announcements"}),
        call(
            "propose_configuration",
            {"changes": [{"key": "announcements.days", "value": 8}]},
        ),
        {"role": "assistant", "content": "已生成预览，请确认编号后保存。"},
    ]
    send = Mock(return_value=(True, "ok"))
    service = FeishuAssistant(
        {},
        send,
        project_root=tmp_path,
        configuration=configuration,
        research=Mock(),
        client=client,
        store=ProposalStore(tmp_path / "assistant.sqlite3"),
        start_workers=False,
    )
    try:
        service.handle("chat", "owner", "把普通公告回看窗口改为8天", "request")
        assert path.read_bytes() == original
        (proposal,) = service.store.recent("chat", "owner")
        action_id = proposal["id"]
        item = service.store.get(action_id, "chat", "owner")
        assert item["status"] == "pending"
        assert item["payload"]["diff"][0]["old"] == 7
        assert item["payload"]["diff"][0]["new"] == 8
        assert "下次任务生效" in item["payload"]["effect"]
        assert any("待确认提案" in args.args[1] for args in send.call_args_list)
        assert "isolated-private-secret" not in str(send.call_args_list)
        service.handle("chat", "other", f"确认 {action_id}", "foreign-confirm")
        assert path.read_bytes() == original
        with patch.object(configuration, "apply", wraps=configuration.apply) as apply:
            service.handle("chat", "owner", f"{decision} {action_id}", "decision")
            service.handle("chat", "owner", f"确认 {action_id}", "repeat")
            assert apply.call_count == (1 if decision == "确认" else 0)
        expected = yaml.safe_load(original)
        if decision == "确认":
            expected["announcements"]["days"] = 8
        assert ConfigStore(path).load_raw() == expected
        assert service.store.get(action_id, "chat", "owner")["status"] == (
            "succeeded" if decision == "确认" else "cancelled"
        )
    finally:
        service.stop()
