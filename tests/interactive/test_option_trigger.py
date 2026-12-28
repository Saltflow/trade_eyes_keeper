"""The real Feishu host and Pi bridge only propose option monitors."""

import pytest

from src.interactive.assistant.trigger_tools import TriggerTools
from src.triggers.models import normalize_spec
from tests.interactive import test_assistant_valuation as host

make_bot, valuation_bot = host.make_bot, host.valuation_bot

VALUE = {
    "symbol": "510300",
    "operation": "value",
    "strategy": "bear_call",
    "params": {"capital": 25000, "hurdle": 0.05},
}
PROTECT = {
    "symbol": "588000",
    "operation": "protect",
    "strategy": "collar",
    "locked": 150000,
    "params": {"exposure": 200000, "shock": 0.10, "loss": 0.05},
}


@pytest.mark.parametrize(
    "option,text,fragment",
    [
        (VALUE, "帮我盯510300，2万5认购熊市价差到年化5%提醒我", "单笔期望简单年化"),
        (
            dict(PROTECT, tier="mixed"),
            "588000领口盯混合行权价，敞口20万可锁15万份",
            "混合行权价",
        ),
        (
            dict(PROTECT, tier="target"),
            "588000领口盯目标挂单，敞口20万可锁15万份",
            "目标挂单",
        ),
        (
            PROTECT,
            "588000领口盯20万敞口，15万份可锁，跌10%最多亏5%时告诉我",
            "可锁定 150000 份",
        ),
    ],
)
def test_option_pi(valuation_bot, option, text, fragment):
    bot = valuation_bot
    service = bot.valuation_triggers
    service.config = lambda: {
        "notification": {"feishu": {"enabled": True}},
        "scheduler": {"data_collection_mode": "three_daily", "run_time": "19:12"},
    }
    args = {"action": "create", "kind": "option", "option": option}
    assert host._preview(bot, args, text)["expires"]
    preview, command = [c.args[1] for c in bot.send_message.call_args_list]
    assert fragment in preview and "19:12" in preview
    if option.get("tier") == "target":
        assert "数量不足也可提醒等待成交" in preview
    bot.handle("chat", "sender", command, "confirmed")
    assert "已提交" in bot.send_message.call_args.args[1]
    store = bot.trigger_store
    item = store.get("sender", 1)
    assert item["spec"]["condition"]["field"].startswith(f"options.{option['symbol']}.")
    with pytest.raises(ValueError):
        normalize_spec(item["spec"])
    binding = item["valuation_binding"]
    assert binding["option"]["params"]["fee"] == 2
    tools = TriggerTools(store, "sender", "chat")
    assert fragment in tools.execute("get", {"number": 1})["message"]
    for action, state in [
        ("pause", "paused"),
        ("resume", "active"),
        ("remove", "deleted"),
    ]:
        args = {"action": action, "group_id": binding["group_id"]}
        assert not service.preview("sender", "other", action, args)["data"]
        data = service.preview("sender", "chat", action, args)["data"]
        token = data["confirmation_token"]
        assert service.activate("sender", "chat", action, token)
        result = service.confirm(
            "sender",
            "chat",
            action + "-confirm",
            {"confirmation_token": token},
            "确认估值规则 " + token,
        )
        assert result["state"] == "committed"
        assert store.get("sender", 1)["state"] == state
    service.load.assert_not_called()
    assert not store.actions("sender")


def test_option_parameter_contract(make_bot):
    service = make_bot().valuation_triggers
    for option in (
        dict(PROTECT, tier="all"),
        dict(PROTECT, tier="mixed", strategy="any"),
        dict(VALUE, tier="book"),
        dict(PROTECT, locked=0),
        dict(PROTECT, params={**PROTECT["params"], "loss": 0.1}),
        dict(VALUE, strategy="any"),
        dict(VALUE, strategy="covered_call"),
        dict(VALUE, params={**VALUE["params"], "first": 65}),
        dict(VALUE, params=PROTECT["params"]),
        dict(VALUE, symbol="588510"),
        dict(VALUE, target_chat="group"),
    ):
        args = {"action": "create", "kind": "option", "option": option}
        assert not service.preview("sender", "chat", "msg", args)["data"]
