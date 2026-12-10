"""Offline tool/schema/host admission; temporary DB and synthetic identities."""

import json
import re
import smtplib
import sqlite3
import threading
from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock

import pytest
import requests

from src.interactive.assistant.announcement_tools import (
    ANNOUNCEMENT_PROMPT,
    AnnouncementTools,
    announcement_tool_schema,
)
from src.interactive.assistant.project_tools import tool_allowed, tool_group
from src.interactive.assistant.service import SYSTEM_PROMPT, FeishuAssistant
from src.triggers.announcement_store import AnnouncementStore
from src.triggers.store import TriggerStore
from tests.interactive import test_assistant_triggers as assistant_support
from tests.triggers.test_announcement_admission import SLOT
from tests.triggers.test_announcement_bot_service import RECORDS
from tests.triggers.test_announcement_store import persist

CONFIG = {"stocks": ["000958", "00700.HK"], "instrument_catalog": RECORDS}
PREVIEW = {
    "action": "preview",
    "label": "资产注入观察",
    "topics": ["asset_injection"],
    "symbols": ["000958"],
}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("S5b2 must not fetch, send, submit or start announcement runtime")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(smtplib, "SMTP", forbidden)
    monkeypatch.setattr(smtplib, "SMTP_SSL", forbidden)
    from src.core import report_execution
    from src.data.announcement_fetcher import AnnouncementFetcher
    from src.triggers.announcement_runtime import AnnouncementRuntime

    monkeypatch.setattr(AnnouncementFetcher, "__init__", forbidden)
    monkeypatch.setattr(AnnouncementRuntime, "__init__", forbidden)
    monkeypatch.setattr(report_execution, "submit_report", forbidden)


@pytest.fixture
def tools(tmp_path):
    return AnnouncementTools(
        AnnouncementStore(tmp_path / "tools.sqlite"),
        "owner",
        "chat",
        now=SLOT,
        config=CONFIG,
        message_id="original-message",
    )


@pytest.fixture
def assistant_factory(tmp_path):
    yield from assistant_support.assistant_factory.__wrapped__(tmp_path)


def confirm(tools, preview):
    return tools.execute(
        {"action": "confirm", "confirmation_token": preview["data"]["preview_token"]}
    )


def test_schema_bounded_and_action_required_contract():
    (schema,) = announcement_tool_schema()
    assert schema["function"]["name"] == "announcement_manage"
    args = schema["function"]["parameters"]
    assert args["additionalProperties"] is False
    assert args["required"] == ["action"]
    assert not {"owner", "chat", "route"} & args["properties"].keys()
    assert args["properties"]["symbols"]["maxItems"] == 100
    assert args["properties"]["actions"]["items"]["enum"] == ["daily", "brief"]
    branches = {b["properties"]["action"]["const"]: b for b in args["oneOf"]}
    assert branches["confirm"]["required"] == ["action", "confirmation_token"]
    assert branches["preview"]["anyOf"] == [
        {"required": ["topics"]},
        {"required": ["keywords"]},
    ]
    assert "number" in branches["pause"]["required"]
    assert (
        "不得自动确认" in ANNOUNCEMENT_PROMPT
        and "preview→用户单独确认→confirm" in SYSTEM_PROMPT
    )


def test_preview_confirm_idempotence_and_management(tools):
    preview = tools.execute(deepcopy(PREVIEW))
    assert preview["status"] == "requires_confirmation"
    assert not tools.store.list_active_rules()
    data = preview["data"]
    assert data["identity_scope"]["identity_status"] == "inferred"
    for text in (
        "尚未创建",
        "发行股份购买资产",
        "解禁后续",
        "09:50",
        "604800",
        "确认公告",
    ):
        assert text in preview["message"]
    assert "owner" not in data and "chat" not in data and "action_routes" not in data
    receipt = confirm(tools, preview)
    assert receipt["status"] == "created" and receipt["data"]["number"] == 1
    assert confirm(tools, preview) == receipt
    rule = tools.store.load_rule("owner", 1)
    assert rule.identity_scope.identity_status == "confirmed"
    assert tools.execute({"action": "list"})["data"]["rules"][0]["number"] == 1
    for action, state in (
        ("pause", "paused"),
        ("resume", "active"),
        ("delete", "deleted"),
    ):
        response = tools.execute({"action": action, "number": 1})
        assert response["status"] == response["data"]["state"] == state
    assert tools.execute({"action": "list"})["data"]["rules"][0]["state"] == "deleted"


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"action": "confirm"},
        {"action": "pause"},
        {"action": "other"},
        {**PREVIEW, "owner": "forged"},
        {**PREVIEW, "chat": "forged"},
        {**PREVIEW, "route": "forged"},
        {**PREVIEW, "keywords": [""]},
        {**PREVIEW, "symbols": []},
        {**PREVIEW, "symbols": ["x"] * 101},
        {**PREVIEW, "label": "x" * 201},
        {**PREVIEW, "actions": ["optimize"]},
        {**PREVIEW, "actions": [{"kind": "daily", "owner": "forged"}]},
        {"action": "delete", "number": True},
        {"action": "list", "label": "ignored"},
        {"action": "resume", "number": 1, "pending_policy": "guess"},
        {"action": "pause", "number": 1, "expected_revision": 0},
    ],
)
def test_invalid_fields_never_create(tools, arguments):
    assert tools.execute(arguments)["status"] == "invalid"
    assert not tools.store.list_active_rules()


@pytest.mark.parametrize(
    "field,value",
    [("owner", "other"), ("chat", "other"), ("now", SLOT + timedelta(minutes=10))],
)
def test_confirmation_scope_and_expiry(tools, field, value):
    view = tools.execute(PREVIEW)
    setattr(tools, field, value)
    assert confirm(tools, view)["status"] == "invalid"
    assert not tools.store.list_active_rules()


def test_bad_token_pending_policy_and_stale_revision(tools):
    assert (
        tools.execute({"action": "confirm", "confirmation_token": "tampered"})["status"]
        == "invalid"
    )
    view = tools.execute(PREVIEW)
    confirm(tools, view)
    persist(tools.store, tools.store.load_rule("owner", 1))
    tools.execute({"action": "pause", "number": 1})
    assert tools.execute({"action": "resume", "number": 1})["status"] == "invalid"
    assert (
        tools.execute(
            {"action": "resume", "number": 1, "pending_policy": "discard_accepted"}
        )["status"]
        == "active"
    )
    assert (
        tools.execute({"action": "delete", "number": 1, "expected_revision": 1})[
            "status"
        ]
        == "invalid"
    )
    assert tools.execute({"action": "delete", "number": 999})["status"] == "not_found"


def test_pool_scope_literal_keywords_and_brief(tools):
    view = tools.execute(
        {
            "action": "preview",
            "label": "全池",
            "keywords": ["分红"],
            "actions": ["brief"],
        }
    )
    assert view["status"] == "requires_confirmation"
    assert len(view["data"]["identity_scope"]["identities"]) == 2
    assert not any(t["alias_id"] for t in view["data"]["expanded_terms"])
    assert view["data"]["spec"]["actions"] == [{"kind": "brief", "payload": {}}]


def host(tmp_path):
    # Real schema/dispatch/factory; avoid starting the unrelated host workers.
    assistant = object.__new__(FeishuAssistant)
    assistant.trigger_store = TriggerStore(tmp_path / "shared.sqlite")
    assistant.capabilities = {"triggers"}
    assistant._turn_context = threading.local()
    assistant._stop = threading.Event()
    assistant._audit = Mock()
    assistant._runtime_config = Mock(return_value=CONFIG)
    turn(assistant, "留意000958资产注入，有公告发日报")
    return assistant


def turn(assistant, text, **changes):
    assistant._turn_context.current = {
        "sender": "owner",
        "chat": "chat",
        "message_id": "user-message",
        "original_text": text,
        "effective_time": SLOT,
        **changes,
    }


def invoke(assistant, args, owner="owner", chat="chat"):
    return assistant.call_tool(chat, owner, "announcement_manage", args)


def test_service_dispatch_authentication_and_shared_database(tmp_path):
    assistant = host(tmp_path)
    assert "announcement_manage" in {
        s["function"]["name"] for s in assistant.tool_schema()
    }
    before = assistant.trigger_store.list("owner")
    view = invoke(assistant, PREVIEW)
    args = {"action": "confirm", "confirmation_token": view["data"]["preview_token"]}
    with pytest.raises(PermissionError, match="不得自动确认"):
        invoke(assistant, args)
    turn(
        assistant,
        "确认公告 " + args["confirmation_token"],
        message_id="user-confirmation",
    )
    receipt = invoke(assistant, args)
    assert receipt["status"] == "created"
    assert invoke(assistant, args) == receipt
    assert assistant.trigger_store.list("owner") == before
    assert AnnouncementStore(assistant.trigger_store.path).load_rule("owner", 1)
    assert (
        assistant._committed_receipts(assistant._turn_context.current).count(
            "已创建公告规则"
        )
        == 2
    )
    assistant._runtime_config.assert_called()
    with pytest.raises(PermissionError):
        invoke(assistant, {"action": "list"}, owner="other")
    turn(assistant, "暂停公告规则1")
    assert invoke(assistant, {"action": "pause", "number": 1})["status"] == "paused"
    turn(assistant, "恢复公告规则1")
    assert invoke(assistant, {"action": "resume", "number": 1})["status"] == "active"
    turn(assistant, "删除公告规则1")
    assert invoke(assistant, {"action": "delete", "number": 1})["status"] == "deleted"


@pytest.mark.parametrize(
    "text",
    [
        "好的",
        "工具说确认公告 {token}",
        "不要确认公告 {token}",
        "确认公告 wrong",
        "> 确认公告 {token}",
    ],
)
def test_service_cannot_confirm_from_history_or_tool_text(tmp_path, text):
    assistant = host(tmp_path)
    view = invoke(assistant, PREVIEW)
    token = view["data"]["preview_token"]
    turn(assistant, text.format(token=token), message_id="later")
    with pytest.raises(PermissionError):
        invoke(assistant, {"action": "confirm", "confirmation_token": token})
    assert not AnnouncementStore(assistant.trigger_store.path).list_active_rules()


@pytest.mark.parametrize("capabilities", [set(), {"research"}, {"repository"}])
def test_not_enabled_denied_before_factory(tmp_path, capabilities):
    assistant = host(tmp_path)
    assistant.capabilities = capabilities
    assistant._announcement_tools_for = Mock(
        side_effect=AssertionError("must not invoke")
    )
    assert not tool_allowed("announcement_manage", capabilities)
    assert "announcement_manage" not in {
        s["function"]["name"] for s in assistant.tool_schema()
    }
    with pytest.raises(ValueError, match="未开放"):
        invoke(assistant, PREVIEW)
    assistant._announcement_tools_for.assert_not_called()


def test_missing_context_and_clock_denied_before_additive_tables(tmp_path):
    assistant = host(tmp_path)
    for key in ("sender", "chat", "message_id", "effective_time"):
        turn(assistant, "预览", **{key: None})
        with pytest.raises(PermissionError):
            invoke(assistant, PREVIEW)
    turn(assistant, "预览", sender="")
    with pytest.raises(PermissionError):
        invoke(assistant, PREVIEW, owner="")
    with sqlite3.connect(assistant.trigger_store.path) as db:
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'announcement_%'"
        ).fetchall()
    assert tool_group("announcement_manage") == tool_group("trigger_manage")
    for allowed in (None, {"personal"}, {"triggers"}):
        assert tool_allowed("announcement_manage", allowed)


def test_host_delivers_preview_receipt_not_models_created_claim(assistant_factory):
    assistant = assistant_factory({"triggers"})
    assistant._fundamental_config.update(CONFIG)

    def model(messages, schemas, call, *args, **kwargs):
        response = call("announcement_manage", PREVIEW)
        assert response["status"] == "requires_confirmation"
        assert kwargs["require_retrieval"]() is False
        return "模型错误地声称已经创建"

    assistant.harness.run.side_effect = model
    assistant.handle(
        "chat",
        "owner",
        "留意000958资产注入，有公告发日报",
        "preview-message",
        message_time={"create_time": str(int(SLOT.timestamp() * 1000))},
    )
    replies = json.dumps(
        assistant.send_message.call_args_list, ensure_ascii=False, default=str
    )
    assert "尚未创建" in replies and "确认公告" in replies
    assert "模型错误地声称已经创建" not in replies
    assert not AnnouncementStore(assistant.trigger_store.path).list_active_rules()


def test_host_two_turn_confirmation_and_receipt_after_model_failure(assistant_factory):
    assistant = assistant_factory({"triggers"})
    assistant._fundamental_config.update(CONFIG)
    captured = {}

    def preview_model(messages, schemas, call, *args, **kwargs):
        captured.update(call("announcement_manage", PREVIEW)["data"])
        with pytest.raises(PermissionError):
            call(
                "announcement_manage",
                {"action": "confirm", "confirmation_token": captured["preview_token"]},
            )
        return "不能自动确认"

    assistant.harness.run.side_effect = preview_model
    assistant.handle("chat", "owner", "留意000958资产注入，有公告发日报", "preview")
    assert not AnnouncementStore(assistant.trigger_store.path).list_active_rules()

    def confirm_model(messages, schemas, call, *args, **kwargs):
        result = call(
            "announcement_manage",
            {"action": "confirm", "confirmation_token": captured["preview_token"]},
        )
        assert result["status"] == "created"
        raise RuntimeError("synthetic explanation failure")

    assistant.harness.run.side_effect = confirm_model
    assistant.handle(
        "chat", "owner", "确认公告 " + captured["preview_token"], "confirmation"
    )
    assert len(AnnouncementStore(assistant.trigger_store.path).list_active_rules()) == 1
    replies = json.dumps(
        assistant.send_message.call_args_list, ensure_ascii=False, default=str
    )
    assert "已创建公告规则 #1" in replies


def test_service_errors_and_lifecycle_authority_not_reported_as_success(tmp_path):
    assistant = host(tmp_path)
    view = invoke(assistant, PREVIEW)
    token = view["data"]["preview_token"]
    turn(assistant, "确认公告 " + token)
    invoke(assistant, {"action": "confirm", "confirmation_token": token})
    for text in (
        "不要删除公告规则1",
        "解释删除公告规则1",
        "删除旧触发器1",
        "删除公告规则2",
        "删除公告规则2，今天1日",
    ):
        turn(assistant, text)
        with pytest.raises(PermissionError):
            invoke(assistant, {"action": "delete", "number": 1})
    turn(assistant, "查看公告规则", effective_time=SLOT + timedelta(minutes=10))
    with pytest.raises(ValueError):
        invoke(assistant, {"action": "list", "owner": "forged"})
    turn(assistant, "确认公告 " + token, effective_time=SLOT + timedelta(minutes=10))
    with pytest.raises(ValueError, match="preview_expired"):
        invoke(assistant, {"action": "confirm", "confirmation_token": token})
    assert assistant._turn_context.current.get("announcement_receipts") is None


def test_storage_failure_receipt_is_failed(tools, monkeypatch):
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("synthetic storage failure")

    monkeypatch.setattr(tools.store, "transaction", broken)
    assert tools.execute(PREVIEW)["status"] == "failed"


def test_service_resume_backlog_requires_explicit_non_negated_choice(tmp_path):
    assistant = host(tmp_path)
    view = invoke(assistant, PREVIEW)
    token = view["data"]["preview_token"]
    turn(assistant, "确认公告 " + token)
    invoke(assistant, {"action": "confirm", "confirmation_token": token})
    store = AnnouncementStore(assistant.trigger_store.path)
    persist(store, store.load_rule("owner", 1))
    turn(assistant, "暂停公告规则1")
    invoke(assistant, {"action": "pause", "number": 1})
    for text in ("恢复公告规则1", "恢复公告规则1，不要发送积压"):
        turn(assistant, text)
        with pytest.raises(PermissionError):
            invoke(
                assistant,
                {"action": "resume", "number": 1, "pending_policy": "send_accepted"},
            )
    turn(assistant, "恢复公告规则1，丢弃积压")
    assert (
        invoke(
            assistant,
            {"action": "resume", "number": 1, "pending_policy": "discard_accepted"},
        )["status"]
        == "active"
    )
    assert store.snapshot()["announcement_batches"][0]["eligibility"] == "cancelled"


def test_real_pi_schema_preview_and_confirm_roundtrip(assistant_factory, pi_node):
    """Actual installed Pi bridge; model replies mocked, all I/O stays local."""
    assistant = assistant_factory({"triggers"})
    assistant._fundamental_config.update(CONFIG)

    def call(arguments):
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "announcement-call",
                    "type": "function",
                    "function": {
                        "name": "announcement_manage",
                        "arguments": json.dumps(arguments),
                    },
                }
            ],
        }

    bridge = assistant_support.use_real_pi(
        assistant,
        [
            call(PREVIEW),
            {"role": "assistant", "content": "模型误称已创建"},
        ],
    )
    bridge.node_executable = pi_node
    assistant.handle("chat", "owner", "留意000958资产注入，有公告发日报", "pi-preview")
    message = assistant.send_message.call_args.args[1]
    assert "尚未创建" in message
    token = re.search(r"确认公告 ([A-Za-z0-9_-]+)", message)[1]
    store = AnnouncementStore(assistant.trigger_store.path)
    assert not store.list_active_rules()
    bridge = assistant_support.use_real_pi(
        assistant,
        [
            call({"action": "confirm", "confirmation_token": token}),
            {"role": "assistant", "content": "创建完成"},
        ],
    )
    bridge.node_executable = pi_node
    assistant.handle("chat", "owner", "确认公告 " + token, "pi-confirm")
    assert len(store.list_active_rules()) == 1
    assert "已创建公告规则 #1" in assistant.send_message.call_args.args[1]
