"""Host-owned valuation previews. Pi never supplies a route or a stock price."""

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
_STRATEGY = {
    "bear_call": "认购熊市价差",
    "bull_call": "认购牛市价差",
    "covered_call": "备兑",
    "protective_put": "保护性认沽",
    "collar": "领口",
    "any": "任一可行策略",
}
_OPTION = r"期权|备兑|领口|保护性?认沽|认购.{0,6}价差|牛市价差|熊市价差|敞口.{0,10}(?:防跌|保护|跌)"
INTENT = re.compile(
    _OPTION + "|"
    r"Brent|布伦特|WTI|BZ=F|CL=F|原油|油价|估值|估价|估算价值|合理价|目标价|内在价值|xborder|valuation|hurdle|"
    r"(?:悲观|乐观|基准)(?:价|线|情景|场景|档|方案|.{0,10}\d+(?:\.\d+)?\s*[%％])|"
    r"要求(?:年)?回报率|(?:low|base|high)\s*\d+\s*[%％]|snapshot_id|估算价格",
    re.IGNORECASE,
)
PROMPT = """
估值价格线是普通触发器的例外。悲观/基准/乐观要求回报率触价通知使用 valuation_get，
再按已核实快照调用 valuation_trigger_preview，禁止复制估值到普通规则或 report_request。
ETF、REIT 自身估值不支持挂线。股票参考估值使用 stock_price，每行一个 scenarios 项和原始 rate，禁止传 hurdle。
510300、588000 的期权机会监视直接用 valuation_trigger_preview，kind=option，不先查基金。option.strategy 分别用 bear_call 认购熊市价差、bull_call 认购牛市价差、covered_call 备兑、protective_put 保护性认沽、collar 领口。
option.operation=value 是一组单笔机会，params 给 capital 和 hurdle。现货策略先问已持有份额，备兑和领口须确认可锁定份额，填 option.locked。
protect 是到期敞口保护，params 给 exposure、shock、loss（跌10%最多亏5%为0.1和0.05），不限策略传 any。未确认可锁定份额按零，不得从敞口推算。条件不明先问。沿用 TEK 采样与报告，不下单。
只对 protect 的 collar 指定 option.tier。当前盘口 book（默认），目标挂单 target（允许深度不足，只提醒等待成交），混合行权价 mixed（按一档数量拆分）。每条规则只监控一档。
BRK.B 悲观 9%、基准 7%、乐观 5%。原文要求悲观与基准均为 7% 时必须澄清，不得擅改或只挂基准。
每条线独立，默认 once、90 天、完整 brief，edge 默认冷却 86400 秒。
等油价下跌再估 00883 仅用 kind=oil_price，默认建议 Brent / brent (BZ=F)，WTI / wti (CL=F) 可选。
先明确市场基准、下跌至 ≤ 的美元/桶数值和命中后 default_model 或 fixed_profile。
配方须先单独 prepare_profile。监控时不得调用 valuation_get get 或立即试算，禁止用触发价当实现油价。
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
                    "预览股票估值价格线、油价下跌至阈值后估 00883，或 kind=option 监视 ETF 期权单笔年化或敞口保护。基金自身不支持挂线。Brent 用 brent，WTI 用 wti。low/base/high 分别为悲观/基准/乐观，7% 传 0.07。参考估值逐行传原档 rate，禁止传 hurdle。"
                    "修改、续期、暂停、恢复、删除必须重新预览整组。不传股价、身份或投递地址。"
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


def _oil_authorized(text: str, oil: dict) -> bool:
    """Never let the model choose a direction or substitute an assumption."""
    if not isinstance(oil, dict) or type(oil.get("value")) not in (float, int):
        return False
    condition = re.compile(
        r"(Brent|布伦特|WTI|原油|油价)\s*(?:原油|油价|价格|期货)?\s*"
        r"(?:跌到|跌至|降至|降到|不高于|小于等于|不超过|≤|<=)\s*"
        r"(-?\d+(?:\.\d+)?)(?![\d.%％倍元])",
        re.IGNORECASE,
    )
    matches = condition.findall(text)
    if len(matches) != 1 or re.search(
        r"涨到|涨至|高于|[>≥]|不要|别|禁止|无需|不用|人民币|港元|港币|现货|不跌|拒绝",
        text.replace("不高于", "≤"),
    ):
        return False
    if re.search(r"实现油价\s*(?:跌到|跌至|降到|降至|≤|<=)", text):
        return False
    # A follow-up may omit the listing, but must not name another security.
    listings = re.findall(
        r"(?<![\w.])([0-9]{4,6})(?:\.HK)?(?![0-9.])",
        condition.sub(" ", text),
        re.IGNORECASE | re.ASCII,
    )
    if any(code not in ("0883", "00883") for code in listings):
        return False
    wti = bool(re.search("WTI", text, re.IGNORECASE))
    return (
        not (wti and re.search("Brent|布伦特", text, re.IGNORECASE))
        and oil.get("benchmark") == ("WTI" if wti else "Brent")
        and Decimal(matches[0][1]) == Decimal(str(oil["value"]))
        and not (
            oil.get("on_hit") == "default_model"
            and re.search("固定配方|实现油价|profile", text, re.IGNORECASE)
        )
        and not (
            oil.get("on_hit") == "fixed_profile"
            and (
                re.search("默认模型", text)
                or not re.search("配方|profile", text, re.IGNORECASE)
            )
        )
    )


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
    if args.get("kind") == "oil_price" and not _oil_authorized(text, args.get("oil")):
        return _denied("assumption_ambiguous")
    if args.get("kind") == "option" and not (
        re.search(_OPTION, text) or context.get("valuation_history")
    ):
        return _denied("assumption_ambiguous")
    response = service.preview(sender, chat, message, args, original_text=text)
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
    lines = [
        *response.get("warnings", []),
        f"估值规则已提交，组 {data['group_id']}，版本 {data['revision']}",
    ]
    for rule in data["rules"]:
        if rule.get("snapshot_ref", {}).get("reference"):
            c = rule["condition"]
            lines.append(
                f"{rule['identity']['symbol']} {_SCENARIO[c['scenario']]} "
                f"折现率 {c['rate']:.0%} · 现价 ≤ {c['value']} {c['currency']}"
            )
        lines.append(
            f"#{rule['number']} {_STATUS[rule['status']]}，"
            f"生效 {rule['effective_at']}，截止 {rule['expires_at']}"
        )
        if rule.get("occurrence_id"):
            lines.append(f"已登记命中 {rule['occurrence_id']}，投递以渠道回执为准。")
    assistant._reply(chat, "\n".join(lines))


def option_summary(option: dict) -> str:
    p = option["params"]
    k = option["strategy"]
    headline = f"{option['symbol']} {_STRATEGY[k]}"

    def percent(key: str) -> str:
        return f"{(Decimal(str(p[key])) * 100).normalize():f}%"

    if option["operation"] == "protect":
        if k == "collar":
            from ...valuation.bear_call import COLLAR_TIERS

            headline += " · " + COLLAR_TIERS[option.get("tier", "book")]
        return (
            f"{headline} · 敞口 {p['exposure']} 元，可锁定 {option['locked']} 份，"
            f"到期跌 {percent('shock')} 时损失不超过 {percent('loss')}。"
            "仅检验该跌幅，不保证最大回撤。"
        )
    method = {
        "history": "长期历史",
        "rv20": "20 日波动调整",
        "rv60": "60 日波动调整",
        "pair_max": "长期与 60 日取较低净收益",
        "three_max": "长期、20 日与 60 日取最低净收益",
    }[p["method"]]
    if k in {"bear_call", "bull_call"}:
        basis = f"保证金上浮 {percent('markup')}，本金"
    else:
        holdings = "已持有" if k == "protective_put" else "可锁定"
        basis = f"{holdings} {option['locked']} 份，用其中 10,000 份，新增现金上限"
    return (
        f"{headline} · 每腿一张，距到期 {p['first']}–{p['last']} 天，"
        f"{basis} {p['capital']} 元，单笔期望简单年化 ≥ {percent('hurdle')}（{method}）"
    )


def _rule(rule: dict) -> str:
    identity = rule["identity"]
    condition = rule["condition"]
    snapshot = rule["snapshot_ref"]
    observed = rule.get("observed") or {}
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
    if option := rule.get("option"):
        p = option["params"]
        depth = (
            "缺报价不触发，数量不足也可提醒等待成交"
            if option.get("tier") == "target"
            else "缺报价或深度不足不触发"
        )
        return (
            f"{number}{option_summary(option)}\n"
            f"每腿每次手续费 {p['fee']} 元，滑点 {p['slip']} 元/份。"
            f"采样 {interval}，以当批盘口为准。{depth}，预览和确认不取行情。\n"
            f"{policy}，有效 {rule['valid_days']} 天，完整{report}，{status} {rule.get('expires_at', '')}"
        )
    if "series" in rule:
        s = rule["series"]
        sample = rule.get("last_sample") or {"last": "—", "source_time": ""}
        ref = rule["profile_ref"] or {}
        return (
            f"{number}00883 {name} HKD · {s['benchmark']} {s['series_id']} "
            f"{s['symbol']} ≤ {condition['value']} USD/bbl，{satisfied}\n"
            f"{s['provider']} · {s['contract']} · {s['calendar']} {s['zone']}\n"
            f"最近报价 {sample['last']} USD/bbl，{sample['source_time']} "
            f"（{rule.get('quote_status', '未采样')}），采样 {interval}，延迟 {s['delay_seconds']} 秒，"
            f"最长报价年龄 {s['max_age_seconds']} 秒\n"
            f"首次有效命中后估值一次，{rule['model_basis']} {ref.get('profile_id', '')}。"
            f"失败不重算，有效 {rule['valid_days']} 天，完整{report}，{status} {rule.get('expires_at', '')}"
        )
    reference = snapshot.get("reference")
    rate = Decimal(str(condition["rate" if reference else "hurdle"])) * 100
    label = "B 级参考估值 · 折现率" if reference else "要求年回报率"
    return (
        f"{number}{name} {identity['symbol']} "
        f"{identity.get('market', '')} {identity.get('share_class') or ''} "
        f"{_SCENARIO[condition['scenario']]} {label} {rate.normalize():f}%\n"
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
    if "series" in data["rules"][0]:
        lines[-1] = (
            "仅一次。两次采样之间可能漏过触价。确认即认可下列连续序列与换月方式。"
        )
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
