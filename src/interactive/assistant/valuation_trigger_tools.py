"""Host-owned valuation previews. Pi never supplies a route or a price."""

from __future__ import annotations

import copy
import re
from decimal import Decimal
from uuid import uuid4

from ..valuation_confirmation import COMMAND, REDACTED_COMMAND

PREVIEW_TOOL = "valuation_trigger_preview"
CONFIRM_TOOL = "valuation_trigger_confirm"
_STATUS = {
    "active": "生效",
    "paused": "暂停",
    "consumed": "已消费，不会再次命中",
    "deleted": "删除",
    "done": "已结束",
}
_SCENARIO = {"low": "悲观", "base": "基准", "high": "乐观"}
INTENT = re.compile(
    r"估值|估价|估算价值|合理价|目标价|内在价值|xborder|valuation|hurdle|"
    r"(?:悲观|乐观|基准)(?:价|线|情景|场景|档|方案|.{0,10}\d+(?:\.\d+)?\s*[%％])|"
    r"要求(?:年)?回报率|(?:low|base|high)\s*\d+\s*[%％]|snapshot_id|估算价格",
    re.IGNORECASE,
)
PROMPT = """
估值价格线是普通触发器的例外。悲观/基准/乐观要求回报率触价通知使用 valuation_get，
再按已核实快照调用 valuation_trigger_preview，禁止复制估值到普通规则或 report_request。
每条线独立，默认 once、90 天、完整 brief，edge 默认冷却 86400 秒。
宿主展示原版预览并单独核对后续用户原文，不能代用户确认或宣称已投递。
"""
_REFERENCE = re.compile(
    r"刚才|上述|上面|以上|那个|这个|前面|之前|按[这那它]|照[这那它]|就[这那它]|"
    r"这[两几些条档个]|那[两几些条档个]|继续|同样|对应|照做|照办|按原|帮我挂|"
    r"\b(?:same|that|those|it|above|continue)\b",
    re.IGNORECASE,
)
_INDEPENDENT = re.compile(
    r"(?:发|生成|推送|申请).{0,6}(?:日报|简报)|(?:日报|简报).{0,6}(?:发|生成|推送)|"
    r"触发器|每周|每天|工作日|定时|公告|分红|派息|收盘|[<>≤≥]|"
    r"(?:跌破|跌到|涨到|高于|低于|大于|小于|到达|达到|价格|股价)\s*\d"
)


def guard(context: dict, name: str, args: dict) -> None:
    """Read-only inspection stays available in valuation turns."""
    if not (
        name == "report_request"
        or name.startswith("bot_command")
        or (
            name == "trigger_manage"
            and args.get("action") not in {"list", "get", "catalog", "preview"}
        )
    ):
        return
    text = context.get("original_text", "")
    if (
        context.get("valuation_read")
        or context.get("valuation_submitted")
        or context.get("valuation_trigger_requested")
        or INTENT.search(text)
        or (
            context.get("valuation_history")
            and (_REFERENCE.search(text) or not _INDEPENDENT.search(text))
        )
    ):
        raise ValueError(
            "估值查询不授权创建普通规则、申请报告或执行命令。请用估值规则预览。"
        )


def schemas() -> list[dict]:
    from ...valuation.triggers import CONFIRM, PREVIEW

    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "parameters": copy.deepcopy(params),
                "description": description,
            },
        }
        for name, params, description in (
            (
                PREVIEW_TOOL,
                PREVIEW,
                (
                    "仅预览快照估值价格线。low/base/high 分别为悲观/基准/乐观，7% 传 0.07。"
                    "修改、续期、暂停、恢复、删除必须重新预览整组。不传价格、身份或投递地址。"
                ),
            ),
            (
                CONFIRM_TOOL,
                CONFIRM,
                "仅允许后续独立用户原文“确认估值规则 <令牌>”。禁止自动确认。",
            ),
        )
    ]


def _denied(code: str) -> dict:
    from ...valuation import Rejected
    from ...valuation.contracts import result

    return result(uuid4().hex, "denied", {}, Rejected(code, "permission").error)


def invoke(assistant, chat: str, sender: str, name: str, args: dict) -> dict:
    context = getattr(assistant._turn_context, "current", None) or {}
    message = context.get("message_id")
    if (
        not assistant.valuation_triggers
        or assistant._active_turns.get(context.get("id")) is not context
        or not all(isinstance(v, str) and v.strip() for v in (sender, chat, message))
        or context.get("chat") != chat
        or context.get("sender") != sender
        or not assistant.personal.route_allowed(chat)
    ):
        return _denied("denied")
    text = context["original_text"]
    service = assistant.valuation_triggers
    context["valuation_trigger_requested"] = True
    if name == CONFIRM_TOOL:
        if context.get("attachments") or context.get("valuation_preview"):
            return _denied("confirmation_required")
        match = COMMAND.fullmatch(text)
        if not match or args != {"confirmation_token": match[1]}:
            return _denied("confirmation_required")
        response = service.confirm(sender, chat, message, args, text)
        if response["state"] == "committed":
            assistant._trigger_changed()
        return response
    if (
        context.get("valuation_preview")
        or context.get("valuation_report_result")
        or assistant._trigger_meta_text(text)
        or not (
            INTENT.search(text)
            or context.get("valuation_read")
            or context.get("valuation_history")
        )
    ):
        return _denied("denied")
    response = service.preview(sender, chat, message, args)
    if response["state"] == "requires_confirmation":
        # Only this host-owned copy may be displayed and activated.
        context["valuation_preview"] = copy.deepcopy(response)
    else:
        context["valuation_failure"] = response["error"]
    return response


def confirm_turn(assistant, context: dict) -> None:
    """Direct command dispatch without exposing approval to the model."""
    sender, chat = context["sender"], context["chat"]
    digest = context["valuation_digest"]
    if (
        context["original_text"] != REDACTED_COMMAND
        or not digest
        or context.get("attachments")
        or not all((sender, chat, context["message_id"]))
        or not assistant.valuation_triggers
        or not assistant.personal.route_allowed(chat)
    ):
        assistant._reply(chat, "估值规则未确认。请在原会话单独发送预览中的确认语。")
        return
    response = assistant.valuation_triggers.confirm_digest(
        sender, chat, context["message_id"], digest
    )
    assistant._audit("tool_result", {"name": CONFIRM_TOOL, "result": response})
    data = response["data"]
    if response["state"] != "committed":
        error = response.get("error") or {}
        assistant._reply(
            chat,
            f"估值规则未确认（{error.get('code', response['state'])}）。"
            f"{error.get('message', '')} 请核对或重新预览。",
        )
        return
    assistant._trigger_changed()
    lines = [f"估值规则已提交，组 {data['group_id']}，版本 {data['revision']}"]
    for rule in data["rules"]:
        lines.append(
            f"#{rule['number']} {_STATUS[rule['status']]}，"
            f"生效 {rule['effective_at']}，截止 {rule['expires_at']}"
        )
        if rule.get("occurrence_id"):
            lines.append(f"已登记命中 {rule['occurrence_id']}，投递以渠道回执为准。")
    assistant._reply(chat, "\n".join(lines))


def _rule(rule: dict) -> str:
    identity = rule["identity"]
    condition = rule["condition"]
    snapshot = rule["snapshot_ref"]
    observed = rule.get("observed") or {}
    rate = Decimal(str(condition["hurdle"])) * 100
    number = f"#{rule['number']} " if rule.get("number") else ""
    satisfied = {None: "未知", True: "已满足", False: "未满足"}[rule.get("satisfied")]
    policy = (
        f"离开后再进入才重发，冷却 {rule['cooldown_seconds']} 秒"
        if rule["policy"] == "edge"
        else "仅一次"
    )
    sampling = rule["sampling"]
    if sampling["mode"] == "interval":
        interval = f"每 {sampling['seconds']} 秒"
    else:
        times = [
            ("工作日 " if slot["skip_weekends"] else "每天 ") + slot["time"]
            for slot in sampling["slots"]
        ]
        interval = sampling["timezone"] + " " + "、".join(times)
    status = _STATUS[
        "consumed"
        if rule.get("consumed") and rule["status"] != "deleted"
        else rule["status"]
    ]
    name = " ".join(identity.get("name", "").split())
    report = "简报" if rule["report"] == "brief" else "日报"
    return (
        f"{number}{name} {identity['symbol']} "
        f"{identity.get('market', '')} {identity.get('share_class') or ''} "
        f"{_SCENARIO[condition['scenario']]} 要求年回报率 {rate.normalize():f}%\n"
        f"现价 ≤ {condition['value']} {condition['currency']}，{satisfied}。"
        f"采样 {interval}，现价 {observed.get('last', '未知')} "
        f"{observed.get('observed_at', '')}\n"
        f"快照 {snapshot['snapshot_id']}（报价日 {snapshot['quote_as_of']}），"
        f"取自 {snapshot['path']}，依据 {rule['model_basis']}\n"
        f"{policy}，有效 {rule['valid_days']} 天，"
        f"完整{report}，{status} {rule.get('expires_at', '')}"
    )


def show_preview(assistant, context: dict) -> str:
    response = context["valuation_preview"]
    data = response["data"]
    diff = data["diff"]
    chat = context["chat"]
    lines = [
        f"估值规则预览 {data['preview_id']}（{diff['action']}，版本 {data['revision']}）",
        "尚未提交。命中后自动投递完整监控池报告至全部启用渠道 "
        + "、".join(data["audience"]),
        (
            "默认按 2026-12-13 规则设置 once、90 天、brief，edge 默认冷却 86400 秒。"
            "可调整后重览。两次采样间的触价可能漏过。"
        ),
    ]
    if diff.get("before"):
        lines.append(f"影响整组 {data['args']['group_id']}")
        lines.extend(["原规则（原预览行情）", *map(_rule, diff["before"])])
    lines.extend(["本次预览", *map(_rule, data["rules"])])
    lines.extend(str(w) for w in response["warnings"])
    lines.append(
        f"如同意，请在展示后 15 分钟内单独发送下列确认语。预计失效 {data['expires_at']}"
    )
    preview = "\n".join(lines)
    token = data["confirmation_token"]
    displayed = assistant._reply(chat, preview) and assistant._reply(
        chat, REDACTED_COMMAND, confirmation_token=token
    )
    if displayed and not assistant.valuation_triggers.activate(
        context["sender"], chat, context["message_id"], token
    ):
        assistant._reply(chat, "估值规则预览未激活，请重新预览。")
    return preview
