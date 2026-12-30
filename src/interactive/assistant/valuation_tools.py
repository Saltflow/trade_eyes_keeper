"""Bind valuation actions exclusively to a live authenticated Feishu turn."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from decimal import Decimal
from uuid import uuid4

from ...valuation import MAX_SYMBOLS, Rejected, profiles
from ...valuation.contracts import PARAMETERS, result, validate_request
from ...valuation.identity import identify
from ...valuation.jobs import ValuationJobs
from ...valuation.reference import check_reference_request
from ...valuation.runner import ExportRunner
from .valuation_trigger_tools import INTENT

_REFRESH = re.compile(r"刷新|重新估|重算|refresh", re.IGNORECASE)
_CANCEL = re.compile(r"取消|撤销|停止|cancel", re.IGNORECASE)
_NEGATED = re.compile(
    r"(?:不要|无需|别|不必|禁止|不想|不用|不需要|不要再|不|do not|don't|never)\s*.{0,8}(?:研究|分析|比较|估值|估价|重算|刷新|取消|撤销|停止|refresh|cancel|valuat)",
    re.IGNORECASE,
)
_TICKER = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:[A-Z][A-Z0-9]*\.SI|[0-9]{4,6}(?:\.(?:SH|SS|SZ|BJ|HK))?|[0-9]{1,3}\.HK|[A-Za-z]{1,10}(?:[.-][A-Za-z])?)(?![A-Za-z0-9_.-])",
    re.IGNORECASE,
)


def schema() -> dict:
    return {
        "type": "function",
        "function": {
            "name": "valuation_get",
            "parameters": copy.deepcopy(PARAMETERS),
            "description": "按本条消息点名的代码用 XBorder 研究、比较同行或查询估值。研究正文用 valuation_report read。股票默认 stock，ETF 和 REIT 分别传 product=etf 或 reit。基金按 fund 原始三档、门槛、单位、reference 及限制展示，不能挂线。年率 7% 传 0.07。BRKB 须澄清。BRK.B 参考估值按原档 rate/price 展示，注明 B 级、非完整内在价值、限制及拒算条件，不套统一 hurdle。悲观 9%、基准 7%、乐观 5%，冲突先澄清。仅明确刷新传 refresh。勿轮询。notify_on_completion 为真时只说正在估算，完成后会回复。否则提供任务编号供查询。完成时列出估值逻辑、场景假设和对应价格。status/cancel 必须指定本人任务编号。逐项说明来源、日期、快照编号、缺口和拒估原因。不得代建规则或发送报告。",
        },
    }


def assumption_schema() -> dict:
    return {
        "type": "function",
        "function": {
            "name": "valuation_assumption",
            "parameters": copy.deepcopy(profiles.PARAMETERS),
            "description": "只接受本条原文明确的公司实现油价 USD/bbl 绝对价格，显式预测期覆盖 low/base/high。evaluate 现在试算，prepare_profile 只保存配方，未估值。禁止传系数、路径、身份或用默认查询替代失败的试算。",
        },
    }


_OIL = re.compile(
    r"油价|实现油|realized[_ ]oil|brent|wti|BZ=F|CL=F|布伦特|原油|USD\s*/\s*bbl",
    re.IGNORECASE,
)
_OIL_UNIT = r"(?:USD\s*/\s*bbl|美[元金]\s*[/／每]\s*桶)"
_OIL_VALUE = re.compile(r"\d+(?:\.\d+)?\s*" + _OIL_UNIT, re.IGNORECASE)
_PRICE = re.compile(
    r"(?:实现油价|实现原油价格?|已实现的油价|realized[_ ]oil[_ ]price(?:_usd_bbl)?)"
    r"\s*(?:固定|设定|设|假设|按|采用|取|调整)?\s*(?:为|到|在|=|：|:)?\s*"
    r"([0-9]+(?:\.[0-9]+)?)\s*" + _OIL_UNIT + r"(?![a-zA-Z0-9%％倍])",
    re.IGNORECASE,
)
_PREPARE = re.compile(
    r"(?:准备|保存|创建|生成|预备).{0,12}(?:配方|profile)|prepare_profile",
    re.IGNORECASE,
)
_TRIAL = re.compile(
    r"估值|估价|估算|试算|重算|估一下|估一估|现在.{0,32}估|evaluate|valuation",
    re.IGNORECASE,
)
_DENY = re.compile(
    r"不要|别|禁止|不必|无需|不用|不想|不按|不是|不采用|不允许|不需要|不准备|不保存|"
    r'do not|don.t|never|引用|转述|[「“『"]',
    re.IGNORECASE,
)
_CONFLICT = re.compile(
    r"Brent|WTI|布伦特|期货|现货|外盘|市场油价|系数|倍数|price_factor|"
    r"(?:仅|只|单独|only).{0,8}(?:悲观|基准|乐观|低情景|中情景|高情景|low|base|high|年|期)|"
    r"仅首年|只有|区间|上下|左右|大约|约为|不超过|至少|至多|[<>≤≥]",
    re.IGNORECASE,
)
_FUTURE = re.compile(
    r"等到|等油价|等实现|届时|命中|触发|提醒|通知|的时候|到时|监控|再估|以后|不估|不算|不试算|暂不|"
    r"明天|下周|如果.{0,10}到|当.{0,20}时|when\b",
    re.IGNORECASE,
)


def _authorize_assumption(args: dict, text: str) -> None:
    """Bind an absolute value to this turn's realized price, never a benchmark."""
    prepare = args["op"] == "prepare_profile"
    if (
        not text
        or _CANCEL.search(text)
        or _DENY.search(text)
        or prepare != bool(_PREPARE.search(text))
        or (not prepare and (_NEGATED.search(text) or not _TRIAL.search(text)))
    ):
        raise Rejected("denied", "permission")
    matches = list(_PRICE.finditer(text))
    if (
        len(matches) != 1
        or len(_OIL_VALUE.findall(text)) != 1
        or Decimal(matches[0][1]) != Decimal(str(args["overrides"][0]["value"]))
        or _CONFLICT.search(text)
        or (not prepare and _FUTURE.search(text))
        or not _has_listing(args["symbol"], _PRICE.sub(" ", text))
    ):
        raise Rejected(
            "assumption_ambiguous",
            "permission",
            "请明确股票代码、公司实现油价和单位 USD/bbl，以及现在试算还是只保存配方。",
        )


def _has_listing(symbol: str, text: str) -> bool:
    expected = identify(symbol)["identity"]["symbol"]
    listings = set()
    for match in _TICKER.finditer(text):
        token = match[0]
        if not token[0].isdigit() and token.upper() != symbol.upper():
            continue
        try:
            listings.add(identify(token).get("identity", {}).get("symbol"))
        except Rejected:
            return False
    return listings == {expected}


def create_jobs(assistant) -> ValuationJobs:
    settings = assistant.settings.valuation
    runner = ExportRunner(
        settings.python, settings.engine, assistant.store.path.parent / "valuation"
    )
    return ValuationJobs(
        assistant.execution_runtime,
        runner,
        transport=assistant.report_transport,
        allowed=lambda chat: (
            not assistant._stop.is_set() and assistant.personal.route_allowed(chat)
        ),
    )


def _authorize(args: dict, text: str) -> None:
    if _NEGATED.search(text):
        raise Rejected("denied", "permission")
    if args["op"] != "get":
        if args["op"] == "cancel" and (
            not _CANCEL.search(text) or args["job_id"] not in text
        ):
            raise Rejected("denied", "permission")
        return
    if (
        _OIL.search(text)
        or not (INTENT.search(text) or re.search(r"研究|投研|研报|分析|同行对比|同业比较|对比同行|三情景", text))
        or (args["refresh"] and not _REFRESH.search(text))
        or _CANCEL.search(text)
        or re.search(
            r"任务进度|任务状态|job_id|status|等到|届时|命中后|到时再",
            text,
            re.IGNORECASE,
        )
    ):
        raise Rejected("denied", "permission")
    tokens = {
        m[0].upper()
        for m in _TICKER.finditer(text)
        if m[0][0].isdigit()
        or m[0].isupper()
        or (
            m[0].upper() in {s.upper() for s in args["symbols"]}
            and re.search(r"[\u4e00-\u9fff]", text)
        )
    }
    tokens -= {
        "USD",
        "CNY",
        "HKD",
        "XBORDER",
        "ETF",
        "REIT",
        "VALUATION",
        "HURDLE",
        "REFRESH",
    }
    listings = set()

    def listing(value: str) -> str:
        entry = identify(value, args["product"])
        if entry.get("error", {}).get("code") == "not_valued":
            return value.upper().partition(".")[0]
        return entry.get("identity", {}).get("symbol", value.upper())

    for token in tokens:
        try:
            listings.add(listing(token))
        except Rejected:
            continue
    if len(listings) > MAX_SYMBOLS:
        raise Rejected(
            "symbol_limit", "permission", "超过单次上限，请先核对完整清单和分批计划。"
        )
    for raw in args["symbols"]:
        if listing(raw) not in listings:
            raise Rejected("denied", "permission", "只能查询本条消息中明确指定的代码。")


def invoke(
    assistant, chat: str, sender: str, arguments: dict, *, assumption: bool = False
) -> dict:
    request = uuid4().hex
    try:
        context = getattr(assistant._turn_context, "current", None)
        if (
            not assistant.valuation
            or not chat
            or not sender
            or not context
            or context.get("chat") != chat
            or context.get("sender") != sender
            or not context.get("message_id")
            or not assistant.personal.route_allowed(chat)
            or assistant._active_turns.get(context.get("id")) is not context
        ):
            raise Rejected("denied", "permission")
        scope = hashlib.sha256(
            json.dumps(["feishu", chat, sender]).encode()
        ).hexdigest()
        if assumption:
            context["valuation_read"] = True
            profile = profiles.build_profile(arguments)
            text = context["original_text"]
            _authorize_assumption(arguments, text)
            jobs = assistant.valuation
            model_version = jobs.runner.check_capabilities()
            saved = jobs.snapshots.profiles.save(
                scope, context["message_id"], request, text, arguments["op"], profile,
                model_version=model_version,
            )
            if arguments["op"] == "prepare_profile":
                return result(
                    request,
                    "ready",
                    saved,
                    warnings=[
                        "仅保存配方，未估值。实际油气模型和数据适用性须在执行时核验。"
                    ],
                )
            context["valuation_submitted"] = True
            return jobs.query(
                scope,
                request,
                {"op": "get", "symbols": [profile["symbol"]]},
                context["message_id"],
                profile_id=saved["profile_id"],
            )
        args = validate_request(arguments)
        _authorize(args, context["original_text"])
        if args["op"] != "get" and context.get("valuation_submitted"):
            raise Rejected("denied", "permission", "请在后续消息中查询或撤销任务。")
        if args["op"] == "get":
            context["valuation_submitted"] = True
        context["valuation_read"] = True
        if args["op"] != "get":
            from ...valuation.reports import RENDER, SEND

            row = assistant.valuation.store.get(args["job_id"])
            if row and row["job_id"] in (RENDER, SEND):
                from .valuation_report_tools import remember

                return remember(
                    context,
                    assistant.valuation.reports.status(
                        scope,
                        context["message_id"],
                        args["job_id"],
                        request,
                        cancel=args["op"] == "cancel",
                    ),
                )
        response = assistant.valuation.query(
            scope, request, args, context["message_id"]
        )
        for item in response["data"].get("items", []):
            if item.get("reference"):
                if args["op"] == "get":
                    check_reference_request(
                        context["original_text"], list(item["scenarios"])
                    )
                if item["state"] == "needs_clarification":
                    context["valuation_failure"] = item["error"]
        return response
    except Rejected as exc:
        data = {}
        if str(exc) in ("reference_rate_mismatch", "reference_rate_unsupported"):
            context["valuation_failure"] = exc.error
            if exc.state == "needs_clarification":
                data = {"question": exc.error["message"]}
        elif exc.state == "needs_clarification":
            data = {
                "question": exc.error["message"],
                "choices": ["现在试算", "只保存配方"],
            }
        return result(request, exc.state, data, exc.error)
