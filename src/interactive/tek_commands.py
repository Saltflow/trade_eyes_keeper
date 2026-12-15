"""Feishu private commands handled locally, without a model or tool route."""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

HELP = """TEK 私聊
/tek 自检　查看生效信号、执行和渠道结果
/tek 自检 12　查看一条规则
/tek 延迟　查看近 24 小时助手响应
/tek 研究　查看主动研究订阅
/tek 订阅 601318　预览新财报触发研究
/tek 订阅 601318 财报 重大公告 估值变化　任选一项或多项，确认后替换原范围
/tek 停止 601318　停止研究该标的
仅跟踪监控池内的沪深、港股和美股公司。"""


def latency_text(path, chat: str, owner: str) -> str:
    from .assistant.latency import read_latency_summary

    stats = read_latency_summary(path, chat=chat, sender=owner, limit=3)
    if not stats["available"]:
        return "延迟记录暂不可用。"
    if not stats["count"]:
        return "本私聊近 24 小时尚无已完成的助手耗时记录。"
    lines = [
        f"本私聊近 24 小时 · {stats['count']} 次助手请求",
        f"中位数 {stats['p50_ms']} 毫秒，P95 {stats['p95_ms']} 毫秒",
        "耗时最长的请求（毫秒）",
    ]
    for t in stats["slowest"]:
        lines.append(
            f"总计 {t['total_ms']} · 收件 {t['receive_ms']} · 排队 {t['queue_ms']} · 模型 {t['model_ms']} · 工具 {t['tool_ms']} · 发送 {t['delivery_ms']}"
        )
    return "\n".join(lines)


def reply(app, chat: str, owner: str, text: str) -> str:
    if not chat or not owner or not app.gate.is_allowed(chat):
        raise PermissionError("missing private authority")
    if not app.assistant_enabled or app.execution_runtime is None:
        return "飞书助手未启用。"
    path = app.execution_runtime.store.path
    args = text.strip().split()[1:]
    if args == ["延迟"]:
        return latency_text(path, chat, owner)
    if args == ["自检"] or (
        len(args) == 2
        and args[0] == "自检"
        and re.fullmatch("[1-9][0-9]{0,8}", args[1])
    ):
        from ..triggers.self_check import describe_signals, inspect_signals

        return describe_signals(
            inspect_signals(path, owner=owner, chat=chat),
            int(args[1]) if len(args) > 1 else None,
        )
    if not args or args[0] not in ("研究", "订阅", "停止", "确认订阅"):
        return HELP
    watch = getattr(app, "research_watch", None)
    if watch is None:
        return "当前未配置主动研究。"
    if args == ["研究"]:
        return watch.describe(chat, owner)
    if len(args) == 2 and args[0] == "停止":
        return watch.remove(chat, owner, args[1])
    if len(args) >= 2 and args[0] == "订阅":
        if len(args) == 2:
            return watch.propose(chat, owner, args[1])
        return watch.propose(chat, owner, args[1], " ".join(args[2:]))
    if len(args) == 3 and args[0] == "确认订阅":
        from .ingress import ingress_valuation_digest
        from .valuation_confirmation import HIDDEN, digest

        proof = ingress_valuation_digest.get() if args[2] == HIDDEN else digest(text)
        if proof:
            return watch.confirm(chat, owner, args[1], proof)
    return HELP


def handle(app, chat, owner, text):
    try:
        body = reply(app, chat, owner, text)
    except ValueError:
        body = "请求未完成，请确认股票代码、监控池范围与主动研究权限。"
    except Exception as exc:  # noqa: BLE001 - never send internal errors to IM
        logger.warning("Private TEK command unavailable (%s)", type(exc).__name__)
        body = "服务暂不可用，请稍后用 /tek 研究 或 /tek 自检 核对状态。"
    app.send_message(chat, body)
