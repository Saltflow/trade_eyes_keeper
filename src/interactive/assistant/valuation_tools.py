"""Bind valuation actions exclusively to a live authenticated Feishu turn."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from uuid import uuid4

from ...valuation import MAX_SYMBOLS, Rejected
from ...valuation.contracts import PARAMETERS, result, validate_request
from ...valuation.identity import identify
from ...valuation.jobs import ValuationJobs
from ...valuation.runner import ExportRunner
from .valuation_trigger_tools import INTENT

_REFRESH = re.compile(r"刷新|重新估|重算|refresh", re.IGNORECASE)
_CANCEL = re.compile(r"取消|撤销|停止|cancel", re.IGNORECASE)
_NEGATED = re.compile(
    r"(?:不要|无需|别|不必|禁止|不想|不用|不需要|不要再|不|do not|don't|never)\s*.{0,8}(?:估值|估价|重算|刷新|取消|撤销|停止|refresh|cancel|valuat)",
    re.IGNORECASE,
)
_TICKER = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:[0-9]{4,6}(?:\.(?:SH|SS|SZ|BJ|HK))?|[0-9]{1,3}\.HK|[A-Za-z]{1,10}(?:[.-][A-Za-z])?)(?![A-Za-z0-9_.-])",
    re.IGNORECASE,
)


def schema() -> dict:
    return {
        "type": "function",
        "function": {
            "name": "valuation_get",
            "parameters": copy.deepcopy(PARAMETERS),
            "description": "仅按本条消息点名的股票查询 XBorder。年率 7% 传 0.07。BRKB 须澄清。仅明确刷新传 refresh。排队或运行时告知 job_id，勿轮询。status/cancel 必须指定本人任务编号。逐项说明来源、日期、快照编号、缺口和拒估原因。不得代建规则或发送报告。",
        },
    }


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
        not INTENT.search(text)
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
    for token in tokens:
        try:
            listings.add(identify(token).get("identity", {}).get("symbol", token))
        except Rejected:
            continue
    if len(listings) > MAX_SYMBOLS:
        raise Rejected(
            "symbol_limit", "permission", "超过单次上限，请先核对完整清单和分批计划。"
        )
    for raw in args["symbols"]:
        entry = identify(raw)
        if entry.get("identity", {}).get("symbol", raw.upper()) not in listings:
            raise Rejected("denied", "permission", "只能查询本条消息中明确指定的代码。")


def invoke(assistant, chat: str, sender: str, arguments: dict) -> dict:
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
        args = validate_request(arguments)
        _authorize(args, context["original_text"])
        if args["op"] != "get" and context.get("valuation_submitted"):
            raise Rejected("denied", "permission", "请在后续消息中查询或撤销任务。")
        if args["op"] == "get":
            context["valuation_submitted"] = True
        context["valuation_read"] = True
        scope = hashlib.sha256(
            json.dumps(["feishu", chat, sender]).encode()
        ).hexdigest()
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
        return assistant.valuation.query(scope, request, args, context["message_id"])
    except Rejected as exc:
        return result(request, exc.state, {}, exc.error)
