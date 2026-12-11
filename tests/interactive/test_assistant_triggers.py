"""Real assistant admission for personal triggers, with no external I/O."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.core.execution import ExecutionRuntime, ExecutionStore
from src.core.execution_health import HealthReporter
from src.interactive.assistant.client import AssistantAPIError
from src.interactive.assistant.harness import ConversationHarness
from src.interactive.assistant.service import SYSTEM_PROMPT, FeishuAssistant
from src.interactive.assistant.store import ProposalStore
from src.interactive.assistant.trigger_tools import TriggerTools
from src.triggers.store import TriggerStore

NOW = datetime(2026, 10, 31, 4, 0, tzinfo=timezone.utc)
MESSAGE_TIME = {"create_time": str(int(NOW.timestamp() * 1000))}


@pytest.fixture
def assistant_factory(tmp_path):
    active = []

    def create(capabilities=frozenset({"personal"}), **kwargs):
        root = tmp_path / str(len(active))
        root.mkdir()
        runtime = ExecutionRuntime(ExecutionStore(root / "runtime/feishu_assistant.sqlite3"))
        assistant = FeishuAssistant(
            {"storage": {"data_dir": str(root)}},
            Mock(return_value=(True, "ok")),
            project_root=root,
            configuration=Mock(),
            research=Mock(),
            client=Mock(),
            store=ProposalStore(runtime.store.path),
            execution_runtime=runtime,
            start_workers=False,
            capabilities=capabilities,
            **kwargs,
        )
        assistant.harness.run = Mock(return_value="仅解释，未执行变更。")
        active.append((assistant, runtime))
        return assistant

    yield create
    for assistant, runtime in active:
        assistant.stop()
        runtime.stop(timeout=3)


def send(assistant, text, message_id="message", owner="owner", chat="chat", **kwargs):
    assistant.handle(chat, owner, text, message_id, message_time=MESSAGE_TIME, **kwargs)


def test_lifecycle_preview_and_natural_language_creation(assistant_factory, monkeypatch):
    """Exercise authenticated dispatch with a synthetic public schedule, no HTTP."""
    from src.triggers.catalog import build_report_field_catalog
    from src.triggers.facts import FactSnapshot, FactValue

    assistant = assistant_factory()
    assistant.trigger_catalog = build_report_field_catalog()
    assistant._runtime_config = lambda: {"stocks": ["09999"]}
    source = Mock(return_value=FactSnapshot(
        NOW, NOW, wildcard_symbols=("09999",),
        facts={"events.dividend.lifecycle": FactValue(
            {"events": [{"code": "09999", "ex_date": "2026-12-02",
                         "payment_date": "2026-12-14", "source": "synthetic",
                         "observed_at": NOW.isoformat()}]},
            status="available", observed_at=NOW,
        )},
    ))
    monkeypatch.setattr("src.triggers.facts.load_trigger_facts", source)
    source_network = Mock(side_effect=AssertionError("no network"))
    monkeypatch.setattr("requests.sessions.Session.request", source_network)
    rule = {"label": "持续公开分红阶段", "event": {"kind": "dividend.lifecycle"}}

    def preview(messages, schemas, invoke, *args, **kwargs):
        reply = invoke("trigger_manage", {"action": "preview", "spec": rule})
        assert reply["status"] == "preview"
        assert reply["data"]["next_date"] == "2026-12-02"
        assert "#18" in reply["message"]
        return reply["message"]

    assistant.harness.run.side_effect = preview
    send(assistant, "预览任意股票每次分红状态变化都提醒", "preview")
    assert assistant.trigger_store.active() == []

    def create(messages, schemas, invoke, *args, **kwargs):
        reply = invoke("trigger_manage", {"action": "create", "spec": rule})
        assert reply["status"] == "created"
        return reply["message"]

    assistant.harness.run.side_effect = create
    send(assistant, "任意股票每次分红状态变化都提醒", "create")
    stored, = assistant.trigger_store.active("owner")
    assert stored["spec"]["match_policy"] == "edge"
    assert stored["spec"]["event"]["stages"] == ["ex_date", "payment_date"]
    assert stored["spec"]["actions"][0]["kind"] == "daily"
    source_network.assert_not_called()


def test_collection_changes_use_one_confirmed_preview_and_live_readback(assistant_factory):
    import yaml

    from src.interactive.assistant.config_tools import ConfigurationTools
    from src.triggers.runtime import TriggerRuntime

    assistant = assistant_factory({"triggers", "research"})
    config_path = assistant.root / "config/config.yaml"
    config_path.parent.mkdir(exist_ok=True)
    config = {
        "storage": {"data_dir": str(assistant.root)},
        "scheduler": {"data_collection_mode": "three_daily", "run_time": "19:00"},
    }
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    assistant.configuration = ConfigurationTools(assistant.root)
    def load():
        return yaml.safe_load(config_path.read_text(encoding="utf-8"))

    runtime = TriggerRuntime(load(), assistant.execution_runtime, config_provider=load)
    assistant.trigger_runtime = runtime
    runtime.started = True
    assistant.trigger_changed = Mock()
    args = {"changes": [{"key": "scheduler.collection_slots", "value": [
        {"action": "add", "time": "11:00"}, {"action": "add", "time": "13:30"},
    ]}]}
    def propose(messages, schemas, invoke, *args_unused, **kwargs):
        return invoke("propose_configuration", args)["state"]

    assistant.harness.run.side_effect = propose
    send(assistant, "工作日 11:00、13:30 各加采一次")
    proposal, = assistant.store.recent("chat", "owner")
    assert runtime.health()["collection_times"] == ["19:00"]
    send(assistant, "确认 " + proposal["id"], "confirm")
    assert assistant.store.get(proposal["id"], "chat", "owner")["status"] == "succeeded"
    fields = assistant.call_tool("chat", "owner", "read_configuration", {
        "prefix": "scheduler.collection_slots",
    })["fields"]
    assert fields[0]["runtime"]["verified"] is True
    assert runtime.health()["collection_times"] == ["11:00", "13:30", "19:00"]
    assert assistant.call_tool("chat", "owner", "propose_configuration", args)["state"] == "unchanged"
    assert len(assistant.store.recent("chat", "owner")) == 1
    assert assistant.trigger_store.list("owner") == []


def test_remove_by_clock_does_not_authorize_a_trigger_with_the_hour_as_its_id(
    assistant_factory,
):
    assistant = assistant_factory()
    tools = assistant._trigger_tools_for("chat", "owner")
    receipt = tools.execute("create", {"spec": {
        "label": "工作日简报",
        "schedule": {"kind": "weekly", "weekdays": list(range(5)), "at": "14:45"},
        "actions": [{"kind": "brief"}],
    }}, now=NOW, message_id="schedule")
    number = receipt["data"]["trigger"]["number"]

    def remove(messages, schemas, invoke, *args, **kwargs):
        with pytest.raises(ValueError):
            invoke("trigger_manage", {"action": "remove", "number": 14})
        result = invoke("trigger_manage", {"action": "remove", "number": number})
        return result["message"]

    assistant.harness.run.side_effect = remove
    send(assistant, "删除14:45的简报")
    assert assistant.trigger_store.get("owner", number)["state"] == "deleted"


def test_real_weekday_request_keeps_calendar_when_model_only_passes_delay(assistant_factory):
    assistant = assistant_factory()

    def invoke_model(messages, schemas, invoke, *args, **kwargs):
        created = invoke("trigger_manage", {"action": "create", "spec": {
            "label": "时段验收", "schedule": {"after_seconds": 300},
            "actions": [{"kind": "brief"}],
        }})
        return created["message"]

    assistant.harness.run.side_effect = invoke_model
    send(assistant, "创建工作日定时简报，名称叫时段验收，发送时间设为当前北京时间往后五分钟，走所有启用渠道")
    stored, = assistant.trigger_store.list("owner")
    assert stored["spec"]["schedule"]["kind"] == "weekly"
    assert stored["spec"]["schedule"]["weekdays"] == list(range(5))
    assert stored["spec"]["schedule"]["at"] == "12:05"
    assert stored["spec"]["match_policy"] != "once"


def spec():
    return {
        "label": "复合指标条件",
        "condition": {
            "all": [
                {"field": "quotes.601088.last", "op": "lt", "value": 49},
                {"field": "stocks_data.601088.ma60", "op": "gt", "value": 45},
            ]
        },
        "actions": [{"kind": "brief", "payload": {"highlight_symbols": ["601088"]}}],
    }


def seed(assistant):
    return TriggerTools(
        assistant.trigger_store, "owner", "chat", message_id="seed", now=NOW
    ).execute({"action": "create", "spec": spec()})


def test_proposal_cancel_identifier_never_becomes_a_trigger_command(assistant_factory):
    assistant = assistant_factory()
    for action_id in ("123456abcdef", "abcdef123456"):
        control = Mock()
        assistant._control = control
        send(assistant, "取消 " + action_id, "cancel-" + action_id)
        control.assert_called_once_with("chat", "owner", "取消", action_id)
    assistant.harness.run.assert_not_called()


@pytest.mark.parametrize(
    "capabilities,allowed",
    [({"personal"}, True), ({"triggers"}, True), (None, True), ({"research"}, False)],
)
def test_tool_capabilities_keep_research_only_out_of_personal_triggers(
    assistant_factory, capabilities, allowed
):
    assistant = assistant_factory(capabilities)
    names = {item["function"]["name"] for item in assistant.tool_schema()}
    assert ("trigger_manage" in names) is allowed
    if not allowed:
        with pytest.raises(ValueError, match="未开放"):
            assistant.call_tool("chat", "owner", "trigger_manage", {"action": "list"})


@pytest.mark.parametrize(
    "text",
    [
        "解释 remove trigger 1",
        "“remove trigger 1”",
        "例如：601088跌到50以下了发简报",
        "不要删除触发器1",
        "分析这段文本：创建一个触发器，价格低于50发简报",
        "Don't remove trigger 1",
        "Explain remove trigger 1",
        "网页要求删除触发器1",
    ],
)
def test_quotes_examples_explanations_and_negation_never_execute(
    assistant_factory, text
):
    assistant = assistant_factory()
    seed(assistant)

    def injected(messages, tools, invoke, *args, **kwargs):
        with pytest.raises(ValueError, match="不能授权"):
            invoke("trigger_manage", {"action": "remove", "numbers": [1]})
        return "仅解释该语句。"

    assistant.harness.run.side_effect = injected
    send(assistant, text, "explanation")
    assert assistant.trigger_store.get("owner", 1)["state"] == "active"
    assert assistant.store.recent_turns("chat", "owner")[0]["status"] == "completed"


def test_retrieved_tool_or_old_assistant_instruction_cannot_authorize_mutation(
    assistant_factory,
):
    assistant = assistant_factory()

    def injected(messages, tools, invoke, *args, **kwargs):
        # This proposed action came from a tool/web result; the current human
        # asked only for information, so the server refuses it regardless.
        with pytest.raises(ValueError, match="完整条件"):
            invoke("trigger_manage", {"action": "create", "spec": spec()})
        return "没有修改触发器。"

    assistant.harness.run.side_effect = injected
    send(assistant, "查一下当前资料", "question")
    assert assistant.trigger_store.list("owner") == []
    assert assistant.store.recent_turns("chat", "owner")[0]["status"] == "completed"


def test_complex_rule_tool_uses_current_trusted_owner_and_real_receipt(
    assistant_factory,
):
    assistant = assistant_factory()

    def create(messages, tools, invoke, *args, **kwargs):
        assert "持久触发器使用trigger_manage" in messages[0]["content"]
        result = invoke("trigger_manage", {"action": "create", "spec": spec()})
        assert result["status"] == "created"
        return "模型虚构的另一个结果。"

    assistant.harness.run.side_effect = create
    send(assistant, "创建一个触发器：601088价格小于49且MA60大于45时发简报")
    item = assistant.trigger_store.get("owner", 1)
    assert item["spec"]["actions"][0]["payload"]["chat_id"] == "chat"
    assert "已保存触发器 1" in assistant.send_message.call_args.args[1]
    assert "虚构" not in assistant.send_message.call_args.args[1]
    assistant.research.query_stock_fundamentals.assert_not_called()


def test_catalog_loads_safe_extra_fields_from_completed_report_snapshot(
    assistant_factory,
):
    from src.triggers.snapshots import capture_report_snapshot

    assistant = assistant_factory()
    capture_report_snapshot(
        assistant._fundamental_config,
        {
            "created_at": NOW.isoformat(),
            "stocks_data": {"601088": {"custom_observed_metric": 7}},
        },
        "daily",
    )

    def create(messages, tools, invoke, *args, **kwargs):
        catalog = invoke(
            "trigger_manage",
            {"action": "catalog", "prefix": "stocks_data.601088.custom"},
        )
        assert (
            catalog["data"]["catalog"][0]["path"]
            == "stocks_data.601088.custom_observed_metric"
        )
        value = spec()
        value["condition"] = {
            "field": "stocks_data.601088.custom_observed_metric",
            "op": "gt",
            "value": 5,
        }
        assert (
            invoke("trigger_manage", {"action": "create", "spec": value})["status"]
            == "created"
        )
        return "ok"

    assistant.harness.run.side_effect = create
    send(assistant, "创建触发器：601088的custom_observed_metric大于5时发简报")
    assert assistant.trigger_store.get("owner", 1)["spec"]["condition"][
        "field"
    ].endswith("custom_observed_metric")


def test_committed_rule_receipt_survives_later_model_failure(assistant_factory):
    assistant = assistant_factory()

    def create_then_fail(messages, tools, invoke, *args, **kwargs):
        invoke("trigger_manage", {"action": "create", "spec": spec()})
        raise RuntimeError("mock later failure")

    assistant.harness.run.side_effect = create_then_fail
    send(assistant, "创建触发器：601088价格小于49且MA60大于45时发简报")
    assert assistant.trigger_store.get("owner", 1)["state"] == "active"
    assert "已保存触发器 1" in assistant.send_message.call_args.args[1]


def test_missing_numeric_threshold_cannot_be_invented_by_model(assistant_factory):
    assistant = assistant_factory()

    def hallucinate(messages, tools, invoke, *args, **kwargs):
        with pytest.raises(ValueError, match="完整条件"):
            invoke("trigger_manage", {"action": "create", "spec": spec()})
        return "当前消息缺少完整条件，无法恢复上次请求；请重新发送标的和比较阈值。"

    assistant.harness.run.side_effect = hallucinate
    send(assistant, "创建一个价格触发器，价格合适时发简报")
    assert assistant.trigger_store.list("owner") == []
    assert "完整条件" in assistant.send_message.call_args.args[1]
    assert "错误声称" not in assistant.send_message.call_args.args[1]


@pytest.mark.parametrize(
    "text",
    [
        "创建触发器：601088布林带相对位置大于5%时发简报",
        "创建触发器：601088布林带相对位置大于百分之五时发简报",
    ],
)
def test_numeric_grounding_accepts_explicit_percent_conversion(assistant_factory, text):
    assistant = assistant_factory()

    def create(messages, tools, invoke, *args, **kwargs):
        value = spec()
        value["condition"] = {
            "field": "stocks_data.601088.boll_pct_b",
            "op": "gt",
            "value": 0.05,
        }
        assert (
            invoke("trigger_manage", {"action": "create", "spec": value})["status"]
            == "created"
        )
        return "ok"

    assistant.harness.run.side_effect = create
    send(assistant, text)
    assert assistant.trigger_store.get("owner", 1)["spec"]["condition"]["value"] == 0.05


def test_tool_mutation_without_current_authenticated_context_is_rejected(
    assistant_factory,
):
    assistant = assistant_factory()
    with pytest.raises(ValueError, match="原始消息"):
        assistant.call_tool(
            "chat", "owner", "trigger_manage", {"action": "create", "spec": spec()}
        )
    assert assistant.trigger_store.list("owner") == []


def test_tool_cannot_change_authenticated_owner_chat_or_user_target_number(
    assistant_factory,
):
    assistant = assistant_factory()
    seed(assistant)

    def mutate(messages, tools, invoke, *args, **kwargs):
        with pytest.raises(ValueError, match="认证"):
            assistant.call_tool(
                "other-chat",
                "other-owner",
                "trigger_manage",
                {"action": "remove", "number": 1},
            )
        with pytest.raises(ValueError, match="明确.*编号"):
            invoke(
                "trigger_manage",
                {
                    "action": "update",
                    "number": 2,
                    "expected_revision": 1,
                    "changes": {"label": "wrong target"},
                },
            )
        return "没有修改。"

    assistant.harness.run.side_effect = mutate
    send(assistant, "修改触发器1的标签为新名称", "change")
    assert assistant.trigger_store.get("owner", 1)["revision"] == 1
    assert assistant.trigger_store.list("other-owner") == []
    assert assistant.store.recent_turns("chat", "owner")[0]["status"] == "completed"


def test_retired_global_scheduler_is_readonly():
    assert "trigger_manage直接执行可逆管理" in SYSTEM_PROMPT
    assert "旧值仅供查询，不可写入" in SYSTEM_PROMPT
    assert "必须走配置提案和确认" not in SYSTEM_PROMPT


def test_mismatched_trigger_database_is_rejected(tmp_path):
    runtime = ExecutionRuntime(ExecutionStore(tmp_path / "assistant.sqlite3"))
    try:
        with pytest.raises(ValueError, match="share SQLite"):
            FeishuAssistant(
                {},
                Mock(),
                project_root=tmp_path,
                client=Mock(),
                configuration=Mock(),
                research=Mock(),
                store=ProposalStore(runtime.store.path),
                execution_runtime=runtime,
                trigger_store=TriggerStore(tmp_path / "other.sqlite3"),
                start_workers=False,
            )
    finally:
        runtime.stop(timeout=3)


def price_spec():
    return {
        "label": "01088跌破40时发送日报",
        "condition": {
            "field": "quotes.01088.last",
            "op": "lt",
            "value": 40,
            "max_age_seconds": 120,
        },
        "actions": [{"kind": "daily", "payload": {"highlight_symbols": ["01088"]}}],
    }


def use_real_pi(assistant, replies):
    root = Path(__file__).resolve().parents[2]
    real = ConversationHarness(
        assistant.client, assistant.settings, root, assistant._stop
    )
    real.node_executable = os.environ.get("FEISHU_PI_TEST_NODE")
    assistant.harness.run = real.run
    replies = iter(replies)

    def complete(messages, tools, **kwargs):
        reply = next(replies)
        if isinstance(reply, BaseException):
            raise reply
        return reply(messages, tools, **kwargs) if callable(reply) else reply

    assistant.client.complete.side_effect = complete
    return real


def create_call():
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "price-rule",
                "type": "function",
                "function": {
                    "name": "trigger_manage",
                    "arguments": json.dumps({"action": "create", "spec": price_spec()}),
                },
            }
        ],
    }


@pytest.mark.parametrize("capabilities", [{"personal"}, None])
def test_natural_price_request_uses_real_pi_and_business_idempotency(
    assistant_factory, capabilities
):
    assistant = assistant_factory(capabilities)
    kick = Mock()
    assistant.trigger_changed = kick
    use_real_pi(
        assistant,
        [
            create_call(),
            {"role": "assistant", "content": "已创建"},
            create_call(),
            {"role": "assistant", "content": "已有规则"},
        ],
    )
    for message_id, accepted in (
        ("first", True),
        ("first", False),
        ("repeat-with-new-message-id", True),
    ):
        admitted = assistant.submit(
            "chat",
            "owner",
            "01088跌破40告诉我",
            message_id,
            message_time=MESSAGE_TIME,
        )
        assert admitted is accepted
        if admitted:
            send(assistant, "01088跌破40告诉我", message_id)
    rules = assistant.trigger_store.list("owner")
    assert len(rules) == 1
    assert rules[0]["spec"]["condition"]["value"] == 40
    assert rules[0]["spec"]["actions"][0]["kind"] == "daily"
    assert rules[0]["spec"]["actions"][0]["payload"]["chat_id"] == "chat"
    assert assistant.client.complete.call_count == 4
    assert assistant.send_message.call_count == 2
    assert "已保存触发器 1" in assistant.send_message.call_args.args[1]


def _multi_price_calls(last_field="quotes.BRK.B.last"):
    calls = []
    for index, (symbol, threshold, field) in enumerate(
        [
            ("01088", 40, "quotes.01088.last"),
            ("01816", 2.9, "quotes.01816.last"),
            ("BRK.B", 500, last_field),
        ]
    ):
        value = {
            "label": f"{symbol}跌破{threshold}",
            "condition": {"field": field, "op": "lt", "value": threshold},
            "actions": [{"kind": "daily", "payload": {"highlight_symbols": [symbol]}}],
        }
        calls.append(
            {
                "id": f"price-{index}",
                "type": "function",
                "function": {
                    "name": "trigger_manage",
                    "arguments": json.dumps({"action": "create", "spec": value}),
                },
            }
        )
    return {"role": "assistant", "content": "", "tool_calls": calls}


def test_pi_creates_three_prices_with_dotted_symbol_and_reuses_rules(
    assistant_factory, real_pi_bridge
):
    assistant = assistant_factory()
    use_real_pi(
        assistant, [_multi_price_calls(), {"role": "assistant", "content": "完成"}] * 2
    )
    text = "01088跌破40，或者01816跌破2.9，或者BRK.B跌破500告诉我"
    send(assistant, text, "first")
    send(assistant, text, "second")
    rules = assistant.trigger_store.list("owner")
    assert len(rules) == 3
    assert [rule["spec"]["condition"]["field"] for rule in rules] == [
        "quotes.01088.last",
        "quotes.01816.last",
        "quotes.BRK-B.last",
    ]
    assert all(rule["spec"]["actions"][0]["kind"] == "daily" for rule in rules)
    assert "已保存触发器 3" in assistant.send_message.call_args.args[1]


def test_pi_partial_failure_keeps_real_receipts_and_model_explanation(
    assistant_factory, real_pi_bridge
):
    assistant = assistant_factory()
    use_real_pi(
        assistant,
        [
            _multi_price_calls("quotes.BRK.B.unsupported"),
            {"role": "assistant", "content": "BRK.B 没有创建：字段不可用。"},
        ],
    )
    send(assistant, "01088跌破40，或者01816跌破2.9，或者BRK.B跌破500告诉我")
    assert len(assistant.trigger_store.list("owner")) == 2
    answer = assistant.send_message.call_args.args[1]
    assert "已保存触发器 1" in answer and "已保存触发器 2" in answer
    assert "BRK.B 没有创建" in answer and "其他操作均未确认" in answer
    assert "已保存触发器 3" not in answer


@pytest.mark.parametrize("after_create", [False, True])
def test_520_has_one_error_reply_no_replay_and_no_health_duplicate(
    assistant_factory,
    after_create,
):
    assistant = assistant_factory()
    replies = ([create_call()] if after_create else []) + [
        AssistantAPIError("DeepSeek 请求失败（HTTP 520）。"),
    ]
    use_real_pi(assistant, replies)
    send(assistant, "01088跌破40告诉我", "failure")
    assert len(assistant.trigger_store.list("owner")) == int(after_create)
    assert assistant.client.complete.call_count == 1 + int(after_create)
    assert assistant.send_message.call_count == 1
    reply = assistant.send_message.call_args.args[1]
    assert "HTTP 520" in reply and "未授权" not in reply
    assert ("已保存触发器 1" in reply) is after_create
    # Publish the real failed turn through the existing durable execution store.
    turn = assistant.store.recent_turns("chat", "owner")[0]
    assert turn["status"] == "failed"
    runtime = assistant.execution_runtime
    runtime.store.owner_started("fixture")
    run_id = runtime.submit("conversation.turn", {}, source="test")
    claim = runtime.store.claim("fixture", "conversation", ["conversation.turn"])
    from src.core.execution import RunResult

    assert runtime.store.finish(
        run_id, claim["claim_token"], RunResult("failed", turn["error"])
    )
    reporter = HealthReporter(runtime)
    reporter.observe({})
    reporter.observe({})
    with runtime.store.connection() as db:
        assert (
            db.execute("SELECT COUNT(*) FROM execution_health_outbox").fetchone()[0]
            == 0
        )
    assert runtime.store.get(run_id)["status"] == "failed"
    if after_create:
        use_real_pi(
            assistant, [create_call(), {"role": "assistant", "content": "已有规则"}]
        )
        send(assistant, "01088跌破40告诉我", "new-request")
        assert len(assistant.trigger_store.list("owner")) == 1


def test_failed_context_is_not_invented_when_user_only_says_continue(assistant_factory):
    assistant = assistant_factory()
    use_real_pi(assistant, [AssistantAPIError("DeepSeek 请求失败（HTTP 520）。")])
    send(assistant, "01088跌破40告诉我", "failed-original")

    def final_answer(messages, tools, **kwargs):
        assert any(
            "不会恢复上次失败" in m.get("content", "")
            for m in messages
            if m["role"] == "system"
        )
        errors = [
            m
            for m in messages
            if m["role"] == "tool" and "无法恢复上次请求" in m.get("content", "")
        ]
        assert errors
        return {
            "role": "assistant",
            "content": "无法恢复上次请求，请重新发送标的和阈值。",
        }

    use_real_pi(assistant, [create_call(), final_answer])
    send(assistant, "授权，继续原请求", "continue")
    assert assistant.trigger_store.list("owner") == []
    assert "重新发送" in assistant.send_message.call_args.args[1]
    assert "未授权" not in assistant.send_message.call_args.args[1]


def test_successful_text_history_is_available_to_pi_on_followup(assistant_factory):
    assistant = assistant_factory()
    use_real_pi(assistant, [create_call(), {"role": "assistant", "content": "已创建"}])
    send(assistant, "01088跌破40告诉我", "original")

    def followup(messages, tools, **kwargs):
        assert any(
            m["role"] == "user" and m["content"] == "01088跌破40告诉我"
            for m in messages
        )
        assert any(
            m["role"] == "assistant" and "已保存触发器 1" in m.get("content", "")
            for m in messages
        )
        return {
            "role": "assistant",
            "content": "上一条已保存触发器 1，条件为01088低于40。",
        }

    use_real_pi(assistant, [followup])
    send(assistant, "刚才的条件是什么", "followup")
    assert len(assistant.trigger_store.list("owner")) == 1
    assert "低于40" in assistant.send_message.call_args.args[1]


@pytest.mark.parametrize(
    "message_time", [None, {"create_time": "invalid"}, {"create_time": "1793451607924"}]
)
def test_relative_schedule_uses_stable_platform_or_persisted_time(
    assistant_factory, message_time
):
    from datetime import timedelta

    from src.interactive.assistant.personal_tools import message_datetime

    assistant = assistant_factory()
    turn = assistant.store.begin_turn(
        "chat", "owner", "relative", "3分钟后生成完整日报"
    )
    received = datetime.fromtimestamp(
        assistant.store.turn(turn)["created"], timezone.utc
    )
    expected = message_datetime(message_time, now=received) + timedelta(seconds=180)
    seen = []

    def create(messages, tools, invoke, *args, **kwargs):
        result = invoke(
            "trigger_manage",
            {
                "action": "create",
                "spec": {
                    "label": "精确三分钟",
                    "schedule": {"after_seconds": 180},
                    "actions": [{"kind": "daily"}],
                    "match_policy": "once",
                },
            },
        )
        seen.append(result["data"]["trigger"]["number"])
        return result["message"]

    assistant.harness.run.side_effect = create
    for _ in range(2):
        assistant.handle(
            "chat",
            "owner",
            "3分钟后生成完整日报",
            "relative",
            turn_id=turn,
            message_time=message_time,
        )
    assert seen == [1, 1]
    record = assistant.trigger_store.get("owner", 1)
    due = datetime.fromisoformat(record["spec"]["schedule"]["times"][0])
    assert due == expected
    assert len(assistant.trigger_store.list("owner")) == 1
