"""命令处理器 — 每个命令接收解析后的对象，返回响应文本。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable

from ...core.config_store import ConfigStore

logger = logging.getLogger(__name__)

CONFIG_PATH = Path(__file__).parent.parent.parent.parent / "config" / "config.yaml"


def _load_config() -> dict:
    return ConfigStore(CONFIG_PATH).load_runtime()


def _update_config(mutate: Callable[[dict], None]) -> dict:
    saved = ConfigStore(CONFIG_PATH).update(mutate)
    logger.info("配置已保存: %s", CONFIG_PATH)
    return saved


def _git_info() -> str:
    """Show the verified running build, including preserved production overlays."""
    from html import escape

    from ...core.build_info import build_label

    return "\n\n<b>运行版本</b>\n<code>" + escape(build_label()) + "</code>"


def handle_help() -> str:
    sections = [
        (
            "📋 监控列表",
            [
                ("/list", "查看监控列表"),
                ("/add 代码,...", "批量添加 例 <code>/add 601728,GOOG,00883</code>"),
                ("/remove 代码,...", "批量移除"),
                ("/save", "保存监控列表到 git"),
            ],
        ),
        (
            "📊 报告触发",
            [
                ("/daily", "触发完整日报"),
                ("/brief [afternoon]", "触发简报（默认早盘）"),
                (
                    "/report_frequency",
                    "查看已停用的旧频次配置；报告调度使用触发器",
                ),
            ],
        ),
        (
            "📈 参考持仓",
            [
                ("/ref_date", "查看参考持仓基期；重置请通过飞书对话提案确认"),
                (
                    "/ref_position set|buy|sell 市场 代码 股数 价格",
                    "按显式成交价修改参考持仓并记录交易",
                ),
            ],
        ),
        (
            "🔔 调度",
            [
                (
                    "/schedule",
                    "只读查看调度；报告调度使用触发器",
                ),
            ],
        ),
        (
            "ℹ️ 其他",
            [
                ("/help", "显示此帮助"),
            ],
        ),
    ]
    parts = ["<b>📖 可用命令</b>"]
    for title, cmds in sections:
        parts.append(f"\n<b>{title}</b>")
        for cmd, desc in cmds:
            parts.append(f"<code>{cmd}</code> — {desc}")
    return "\n".join(parts) + _git_info()


def handle_list() -> str:
    config = _load_config()
    stocks = config.get("stocks", [])
    if not stocks:
        return "监控列表为空。使用 <code>/add 代码</code> 添加。"

    lines = [f"<b>监控列表</b>（共 {len(stocks)} 只）"]
    for code in stocks:
        lines.append(f"<code>{code}</code>")
    return "\n".join(lines)


def _change_watchlist(action: str, codes: list[str]) -> str:
    from ..assistant.config_tools import ConfigurationTools

    tools = ConfigurationTools(CONFIG_PATH.parent.parent)
    proposals = tools.propose_watchlist(action, codes)
    if not proposals:
        return "监控列表无变更（标的已存在或无需移除）。"
    proposal = proposals[0]
    tools.apply(proposal)
    change = next(x for x in proposal["diff"] if x["key"] == "stocks")
    before, after = change["old"], change["new"]
    changed = (
        [x for x in after if x not in before]
        if action == "add"
        else [x for x in before if x not in after]
    )
    label = "添加" if action == "add" else "移除"
    return (
        f"✅ 已{label} {len(changed)} 只：{' '.join(map(str, changed))}\n当前共 {len(after)} 只"
    )


def handle_add(codes: list[str]) -> str:
    return _change_watchlist("add", codes)


def handle_remove(codes: list[str]) -> str:
    return _change_watchlist("remove", codes)


def handle_save(config_path=None) -> str:
    from ...core.config_store import save_configuration

    return save_configuration(config_path or CONFIG_PATH)


def _submit_report(kind, report_id, *, sender, chat_id, request_id):
    """Keep the real report receipt; formatting belongs to the command adapter."""
    from ..assistant.report_tools import ReportTools

    return ReportTools(
        _load_config(), owner=sender, chat_id=chat_id, config_path=CONFIG_PATH
    ).submit(
        kind=kind, report_id=report_id, force=True, request_id=request_id, source="bot"
    )


def _report_response(label, receipt):
    return (
        f"⏳ {label}请求已登记。运行 ID：{receipt['run_id']}；"
        f"当前状态：{receipt['status']}。完整报告通过全部已启用渠道通知；"
        "入队不代表执行成功或已经送达。"
    )


def handle_brief(
    report_id: str = "morning_snapshot", *, sender=None, chat_id=None, request_id=None
) -> str:
    label = "早盘简报" if report_id == "morning_snapshot" else "收盘简报"
    try:
        receipt = _submit_report(
            "brief", report_id, sender=sender, chat_id=chat_id, request_id=request_id
        )
        return _report_response(label, receipt)
    except Exception:
        logger.exception("简报请求未获得可确认的执行回执")
        return f"❌ {label}请求未获得可确认的执行回执，请查看服务日志。"


def handle_daily(*, sender=None, chat_id=None, request_id=None) -> str:
    try:
        receipt = _submit_report(
            "daily", "morning_snapshot", sender=sender,
            chat_id=chat_id, request_id=request_id,
        )
        return _report_response("完整日报", receipt)
    except Exception:
        logger.exception("日报请求未获得可确认的执行回执")
        return "❌ 日报请求未获得可确认的执行回执，请查看服务日志。"


def handle_daily_report_frequency(frequency: str | None = None) -> str:
    """Retired fixed-report configuration remains readable, never writable."""
    if frequency:
        return "❌ 固定日报频次入口已停用；请使用 trigger_manage 管理报告触发器。"
    current = (_load_config().get("scheduler", {}) or {}).get("daily_report_frequency", "daily")
    return f"旧日报频次配置: {current}（已停用）；报告调度请使用 trigger_manage。"


def handle_schedule(action: str, task_id: str, time_str: str) -> str:
    """Read existing schedules; report creation belongs to managed triggers."""
    if action != "view" or task_id or time_str:
        return "❌ 固定报告调度入口已停用；请使用 trigger_manage 管理报告触发器。"
    from ...core.schedule_manager import get_schedule_manager

    mgr = get_schedule_manager()
    if mgr is None:
        return "❌ 调度管理器未启动"
    items = mgr.get_schedule()
    if not items:
        return "当前无调度任务"
    return "<b>当前调度</b>\n" + "\n".join(
        f"<code>{s['name']}</code>: {s['time']} ({s['timezone']})" for s in items
    )


def handle_ref_position(action: str, group: str, code: str, shares: int, price: float) -> str:
    from ...core.ref_portfolio import adjust_reference_position

    return adjust_reference_position(CONFIG_PATH, action, group, code, shares, price)


def handle_ref_date(date_str: str | None = None) -> str:
    from ...core.ref_portfolio import reference_status

    return reference_status(CONFIG_PATH, date_str)


def prepare_ref_date(date_str: str) -> dict:
    from ...core.ref_portfolio import prepare_reference_reset

    return prepare_reference_reset(CONFIG_PATH, date_str)


def apply_ref_date(plan: dict) -> str:
    from ...core.ref_portfolio import apply_reference_reset

    return apply_reference_reset(CONFIG_PATH, plan)
