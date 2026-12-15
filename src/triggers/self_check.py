"""Read-only reconciliation of trigger evaluations, work and channel receipts."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

from zoneinfo import ZoneInfo

from .source_health import LABELS, latest_receipt

# Never echo owner IDs, event bodies, provider errors or arbitrary channel names.
CHANNELS = {"email": "邮件", "feishu": "飞书", "telegram": "Telegram"}
EVALUATIONS = {
    "missing": "尚无评估",
    "stale": "行情或资料过期",
    "waiting": "等待数据",
    "unknown": "数据不足",
    "blocked": "估值线阻塞",
    "missed": "错过事件",
    "false": "条件未满足",
    "matched": "条件满足",
    "scheduled": "按时间评估",
    "event": "跟踪事件",
}
OUTCOMES = {
    "queued": "排队或执行中",
    "failed": "执行失败",
    "cancelled": "已取消",
    "uncertain": "执行结果待核对",
    "partial": "部分完成",
    "missing": "缺少执行回执",
    "completed": "执行完成",
}
RECEIPTS = {
    "sent": "已确认",
    "failed": "失败",
    "unknown": "待核对",
    "skipped": "未发送",
    "partial": "部分发送",
}


def _object(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _evaluation(row: sqlite3.Row) -> str:
    info = _object(row["diagnostic"])
    if row["blocked"]:
        return "blocked"
    if not info:
        return "missing"
    if info.get("status") == "missed":
        return "missed"
    if info.get("status") == "waiting_for_data":
        return "waiting"
    if info.get("truth") not in ("true", "false"):
        reasons = info.get("reasons") or []
        if isinstance(reasons, list) and any(
            str(x).endswith(":stale") for x in reasons
        ):
            return "stale"
        return "unknown"
    if info["truth"] == "false":
        return "false"
    # A true filter alone is not a due event or a newly crossed price line.
    spec = _object(row["spec"])
    if "schedule" in spec:
        return "scheduled"
    if "event" in spec:
        return "event"
    return "matched"


def _action(row: sqlite3.Row) -> dict:
    data = _object(row["result"])
    state = row["state"]
    outcome = {
        "failed": "failed",
        "cancelled": "cancelled",
        "completed": "completed",
        "succeeded": "completed",
        "uncertain": "uncertain",
        "pending": "queued",
        "submitting": "queued",
        "submitted": "queued",
    }.get(state, "uncertain")
    if data.get("status") == "partial" and outcome in ("completed", "uncertain"):
        outcome = "partial"
    if state == "submitted" and not row["execution_state"]:
        outcome = "missing"
    deliveries = data.get("deliveries")
    receipts = {}
    pdf = None
    if isinstance(deliveries, dict):
        for key in CHANNELS:
            if key not in deliveries:
                continue
            receipt = deliveries[key]
            status = receipt.get("status") if isinstance(receipt, dict) else None
            if (
                key == "email"
                and isinstance(receipt, dict)
                and isinstance(receipt.get("pdf"), dict)
            ):
                value = receipt["pdf"].get("status")
                if isinstance(value, str) and value in RECEIPTS:
                    pdf = value
            if status != "not_requested":
                receipts[key] = (
                    status
                    if isinstance(status, str) and status in RECEIPTS
                    else "unknown"
                )
    return {
        "number": row["number"],
        "kind": row["kind"],
        "outcome": outcome,
        "receipts": receipts,
        "pdf": pdf,
        "updated_at": row["updated_at"],
    }


def _observation(row: sqlite3.Row) -> str | None:
    """Unknown quotes can leave last_evaluated_at pointing at a previous slot."""
    slot = _object(row["diagnostic"]).get("collection_slot")
    for label, raw in (("采集时段", slot), ("最近评估", row["last_evaluated_at"])):
        if not isinstance(raw, str):
            continue
        try:
            stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if stamp.tzinfo:
            return (
                label
                + " "
                + stamp.astimezone(ZoneInfo("Asia/Shanghai")).strftime(
                    "%Y-%m-%d %H:%M 北京时间"
                )
            )
    return None


def _stale_quotes(raw: str) -> list[str]:
    reasons = _object(raw).get("reasons")
    if not isinstance(reasons, list):
        return []
    return sorted(
        {
            m[1]
            for reason in reasons
            if isinstance(reason, str)
            and (m := re.fullmatch(r"quotes\.([A-Z0-9-]{1,15})\.\w+:stale", reason))
        }
    )


def evaluation_counts(path: Path) -> dict[str, int]:
    """Content-free heartbeat view over active rules only."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""SELECT t.spec,s.diagnostic,l.blocked
            FROM trigger_definitions t LEFT JOIN trigger_state s USING(owner,number)
            LEFT JOIN valuation_lines l USING(owner,number) WHERE t.state='active'""")
        return dict(Counter(_evaluation(row) for row in rows))


def inspect_signals(path: Path, *, owner: str, chat: str) -> dict:
    """Take one consistent snapshot. A previous revision cannot explain a new rule."""
    if not owner or not chat:
        raise ValueError("missing scope")
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        rules = db.execute(
            """
            SELECT t.number,t.spec,s.last_evaluated_at,s.diagnostic,l.blocked
            FROM trigger_definitions t
            LEFT JOIN trigger_state s USING(owner,number)
            LEFT JOIN valuation_lines l USING(owner,number)
            WHERE t.owner=? AND t.state='active' AND (l.chat IS NULL OR l.chat=?)
            ORDER BY t.number""",
            (owner, chat),
        ).fetchall()
        # Keep the latest action per kind, also for settled one-shot rules.
        actions = db.execute(
            """
            WITH ranked AS (
              SELECT a.*,row_number() OVER (
                PARTITION BY a.number,a.kind ORDER BY a.created_at DESC,a.rowid DESC
              ) AS pos
              FROM trigger_actions a
              JOIN trigger_definitions t USING(owner,number,revision)
              LEFT JOIN valuation_lines l USING(owner,number)
              WHERE a.owner=? AND (l.chat IS NULL OR l.chat=?)
                AND t.state IN ('active','done','consumed')
                AND a.kind IN ('daily','brief')
            )
            SELECT a.*,r.status AS execution_state FROM ranked a
            LEFT JOIN execution_runs r ON r.id=a.run_id
            WHERE pos=1 ORDER BY a.updated_at DESC""",
            (owner, chat),
        ).fetchall()
        _, checks = latest_receipt(db)
        feeds = {
            r["number"]: "events."
            + (_object(r["spec"]).get("event") or {}).get("kind", "")
            for r in rules
        }
        last = db.execute("""SELECT status,finished FROM execution_runs
            WHERE job_id='triggers.evaluate' ORDER BY seq DESC LIMIT 1""").fetchone()
    return {
        "rules": [
            {
                "number": r["number"],
                "evaluation": _evaluation(r),
                "feed": feeds[r["number"]],
                "at": _observation(r),
                "stale_quotes": _stale_quotes(r["diagnostic"]),
            }
            for r in rules
        ],
        "source_checks": {p: c for p, c in checks.items() if p in feeds.values()},
        "actions": [_action(a) for a in actions],
        "evaluator": dict(last) if last else None,
    }


def describe_signals(report: dict, number: int | None = None) -> str:
    rules = [r for r in report["rules"] if number is None or r["number"] == number]
    actions = [a for a in report["actions"] if number is None or a["number"] == number]
    if number and not (rules or actions):
        return "未找到本会话可查看的规则或回执。"
    counts = Counter(r["evaluation"] for r in rules)
    lines = [f"信号自检 · {len(rules)} 条生效规则"]
    if number and rules and rules[0].get("at"):
        lines.append(rules[0]["at"])
    evaluator = report["evaluator"]
    if evaluator and evaluator["status"] in ("failed", "unknown", "partial"):
        lines.append("最近一轮评估异常，以下为已保存的结果。")
    elif not evaluator:
        lines.append("尚无评估任务记录。")
    for key, label in EVALUATIONS.items():
        if counts[key]:
            identifiers = "、".join(
                str(r["number"]) for r in rules if r["evaluation"] == key
            )
            lines.append(
                f"{label} {counts[key]} 条"
                + (
                    f"（{identifiers}）"
                    if number or key not in ("matched", "false", "event", "scheduled")
                    else ""
                )
            )
    for path in sorted({r.get("feed") for r in rules} & LABELS.keys()):
        check = report.get("source_checks", {}).get(path)
        if not check:
            lines.append(f"{LABELS[path]}暂无采集回执，不能判断是否有事件。")
        elif check["status"] == "unavailable":
            reason = (
                "采集超时" if check.get("reason") == "budget_exhausted" else "采集失败"
            )
            lines.append(f"{LABELS[path]}{reason}，不能据此判断没有事件。")
        elif check["status"] == "partial":
            lines.append(f"{LABELS[path]}只取得部分数据，未覆盖的标的仍可能有事件。")
        else:
            lines.append(f"{LABELS[path]}最近一次采集完成。")
        if check.get("recovery"):
            lines.append(f"以上为第 {check['recovery']} 次自动复查结果。")
    stale = sorted({s for r in rules for s in r.get("stale_quotes", [])})
    if stale:
        lines.append("过期行情 " + "、".join(stale[:12]) + "，需等有效报价再判断。")
    if actions:
        lines.append("各规则最近一次动作（含已结束规则，最多 12 项）")
    for a in actions[:12]:
        channels = "、".join(
            CHANNELS[k] + RECEIPTS[v] for k, v in a["receipts"].items()
        )
        if a.get("pdf"):
            channels += "（邮件 PDF" + RECEIPTS[a["pdf"]] + "）"
        if not channels and a["outcome"] in ("completed", "partial", "uncertain"):
            channels = "无渠道回执"
        kind = "日报" if a["kind"] == "daily" else "简报"
        lines.append(
            f"{a['number']} · {a['updated_at'][:10]} {kind} {OUTCOMES[a['outcome']]}　{channels}".rstrip()
        )
    if not actions:
        lines.append("没有对应的日报或简报动作记录。")
    if number is None:
        lines.append("条件满足不等于本轮新触发。用 /tek 自检 规则编号 查看单条。")
    return "\n".join(lines)
