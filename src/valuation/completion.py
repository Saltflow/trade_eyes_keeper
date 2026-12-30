"""Return a deferred valuation once to its authenticated Feishu conversation."""

from __future__ import annotations

import logging
from uuid import uuid4

from .brief import LABELS, stock_lines

logger = logging.getLogger(__name__)


def _table(db, name: str) -> bool:
    return bool(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
    )


def subscribe(jobs, job: str, message: str) -> bool:
    from .reports import scope_for

    with jobs.store.connection() as db:
        if not _table(db, "conversation_turns"):
            return False
        row = db.execute(
            "SELECT j.scope,t.chat,t.sender FROM valuation_jobs j "
            "JOIN conversation_turns t ON t.message_id=j.message "
            "WHERE j.id=? AND j.message=? AND j.cancelled=0",
            (job, message),
        ).fetchone()
        if not row or scope_for(row["chat"], row["sender"]) != row["scope"]:
            return False
        db.execute(
            "INSERT OR IGNORE INTO valuation_followups(job,origin) VALUES (?,?)",
            (job, message),
        )
        return True


def ready_jobs(db) -> list[str]:
    # The worker can finish between the foreground timeout and registration.
    # Reconcile durable subscriptions independently of the run sequence cursor.
    if not _table(db, "valuation_followups") or not _table(db, "conversation_turns"):
        return []
    return [
        r[0]
        for r in db.execute("""
        SELECT f.job FROM valuation_followups f
        JOIN valuation_jobs j ON j.id=f.job
        JOIN conversation_turns t ON t.message_id=f.origin
        WHERE f.queued=0 AND j.cancelled=0 AND t.status NOT IN ('queued','running')
        AND NOT EXISTS (
            SELECT 1 FROM valuation_items i JOIN execution_runs r ON r.id=i.run
            WHERE i.job=f.job AND r.status IN ('queued','running')
        )""")
    ]


def _summary(item: dict, question: str = "") -> str:
    identity = item.get("identity", {})
    name = identity.get("name", "")
    symbol = identity.get("symbol") or item.get("requested", "")
    header = f"{symbol} {name}".strip()
    error = item.get("error") or {}
    if item["state"] not in ("ready", "partial"):
        code = error.get("code")
        reason = (
            {
                "timeout": "估值超时，未取得完整结果。",
                "stale_source": "报价、财报或股本的时点核验未通过，已停止出价。",
                "execution_unknown": "执行中断，未确认结果。",
                "calculation_error": "XBorder 计算失败，未取得有效估值。",
                "engine_unavailable": "估值服务当前不可用。",
                "invalid_package": "估值原件校验失败，未发布结果。",
                "version_mismatch": "估值过程中的引擎标识或导出契约不一致。",
                "product_unsupported": "当前模型不支持该证券类型。",
                "not_valued": "该证券暂不具备出价条件。",
            }.get(code)
            if code == error.get("message")
            else None
        )
        reason = (
            reason
            or error.get("message")
            or item.get("refusal_detail")
            or "；".join(item.get("gaps", []))
        )
        return f"{header} · 未能出价\n{(reason or '缺少有效证据')[:350]}"
    rows = [
        f"{header} · 报价日 {item['quote_as_of']}"
        if item.get("quote_as_of")
        else header
    ]
    if item.get("research_kind") == "conditional":
        rows.append("条件估值 · " + "。".join(item["conditions"]) + "。不能挂线。")
    if "fund" in item or item.get("reference"):
        view = item.get("fund", item)
        if item.get("reference"):
            from . import Rejected, reference

            try:
                reference.check_reference_request(question, list(view["scenarios"]))
            except Rejected as exc:
                return f"{header} · {exc.error['message']}"
            rows.append(reference.disclosure(view["quality"]))
        elif view.get("hurdle_basis") != "discount_only":
            rows.append(
                "参考估值，非完整内在价值"
                if view.get("reference")
                else view.get("model_name") or view["valuation_basis"]
            )
        discount_only = view.get("hurdle_basis") == "discount_only"
        if discount_only:
            rows.append(
                ("参考估值 · " if view.get("reference") else "")
                + "同一现金流，仅改变折现率"
            )
        for key, point in view["scenarios"].items():
            label = "折现率" if discount_only else LABELS[key]
            for selected in view.get("selected_points", {}).get(key, [point]):
                rows.append(
                    f"{label} {selected['rate']:.2%} → {selected['price']:.4f} {view['unit']}"
                )
        if "fund" in item:
            if view.get("base_assumptions"):
                rows.append(view["base_assumptions"])
            rows.append(view["meaning"])
            rows.extend(view["quality"]["limitations"][:2])
            if view["quality"].get("reject_if"):
                rows.append("拒算条件 " + "、".join(view["quality"]["reject_if"]))
    else:
        rows.extend(stock_lines(item))
        if item["state"] == "partial":
            rows.append("仅部分可用 · " + "、".join(item["gaps"])[:180])
        if item.get("profile_id"):
            rows.append("自定义假设 " + item["profile_id"])
        for warning in item.get("warnings", []):
            if "未取得复权序列，不提供历史全收益" in warning:
                if warning.startswith("同行 ") and "已跳过" not in warning:
                    continue
                warning = warning.split("日线使用通过收盘和有效期校验的缓存")[0]
            if (
                warning.startswith(("质量等级", "港股行情", "港股股本", "美股行情"))
                or warning.startswith(("目标", "同行 ", "A/H "))
                and ("行情" in warning or "已跳过" in warning)
                or "月报普通股净额" in warning
                or "与东方财富 HK_SHARES 一致" in warning
            ):
                rows.append(warning[:220])
    rows.append("快照 " + item["snapshot_id"])
    return "\n".join(rows)


def foreground(answer: dict, question: str) -> str | None:
    """Use the same receipt for cache hits and the eventual completion."""
    data = answer.get("data", {})
    if answer.get("state") in ("queued", "running") and data.get(
        "notify_on_completion"
    ):
        symbols = "、".join(data["request"]["symbols"])
        return f"正在估算 {symbols}，完成后会在这里回复。"
    items = data.get("items")
    if items and all(
        i.get("state") in ("ready", "partial")
        and not i.get("reference")
        and ("fund" not in i or i["fund"].get("research"))
        for i in items
    ):
        return "【XBorder 估值结果】\n" + "\n\n".join(
            _summary(i, question) for i in items
        )
    return None


def deliver(assistant, app, job: str) -> dict:
    from .reports import scope_for

    jobs = getattr(assistant, "valuation", None)
    if not jobs:
        return {"outcome": "failed", "reason": "valuation_unavailable"}
    with jobs.store.connection() as db:
        row = db.execute(
            "SELECT j.scope,j.message,t.chat,t.sender,t.question FROM valuation_followups f "
            "JOIN valuation_jobs j ON f.job=j.id "
            "JOIN conversation_turns t ON t.message_id=f.origin "
            "WHERE j.id=? AND f.queued=1 AND j.cancelled=0",
            (job,),
        ).fetchone()
    if (
        not row
        or scope_for(row["chat"], row["sender"]) != row["scope"]
        or not app.gate.is_allowed(row["chat"])
    ):
        return {"outcome": "failed", "reason": "valuation_route_unavailable"}
    try:
        status = jobs.query(
            row["scope"], uuid4().hex, {"op": "status", "job_id": job}, row["message"]
        )
        if status["state"] in ("queued", "running", "cancelled"):
            return {"outcome": "failed", "reason": "valuation_state_changed"}
        body = "\n\n".join(
            _summary(i, row["question"]) for i in status["data"]["items"]
        )
    except Exception:
        logger.exception("Cannot read completed valuation %s", job)
        body = "任务已结束，但结果读取失败，暂不能确认估值。"
    text = f"【XBorder 估值结果】\n{body}\n任务 {job}"
    receipt = app.send_personal_message(row["chat"], assistant.redact(text))
    if not isinstance(receipt, dict) or (
        receipt.get("outcome") == "sent"
        and not str(receipt.get("platform_message_id") or "").strip()
    ):
        return {"outcome": "unknown", "reason": "valuation_receipt_missing"}
    return receipt
