"""Date-first, read-only projections of the public distribution calendar."""

from __future__ import annotations

import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from ...data.dividend_events import DailyDividendEventResolver
from ...triggers.dividend_lifecycle import PATH, STAGES, ZONE, targets
from ...triggers.facts import monitored_symbols

# Bound on-demand source work per question. Single-code queries touch only
# that security. Pool queries share a deadline; keep known plans on timeout.
# An interactive request has time for a slow official site. Keep the same
# wall-clock allowance for a pool as for one security and honor explicit caps.
LOOKUP_SECONDS = 45
WORKERS = 4
PREVIEW_ROWS = 12
CALENDAR = "dividend:upcoming"
TOPIC = re.compile(r"派息|分红|分紅|发息|派发股息|除净|除淨|除权|除息|股息")
WHEN = re.compile(
    r"最近|近期|本周|今天|今日|下[次一回]|什么时候|啥时候|何时|哪天|几时|日期|时间|有没|快要|是不是|要派|查一?下|状态变[化更]|派息了吗|分红了吗|派息日|除息日|派多少|哪一[天日]"
)
OTHER = re.compile(
    r"提醒|设置|取消|订阅|持仓|仓位|触发|规则|通知|发给|推送|日报|简报|到账|入账|历史|去年|股息率|分红率|研究|估值|收益|买入|卖出|代码库|文档|为什么|原因|如何|对比|比较|不要|不用|别查|暂停|删除|修改|新建|报告|策略"
)
NUMERIC = re.compile(r"(?<![0-9])([0-9]{5,6})(?![0-9])")


def date_query(text: str, previous: str, *, snapshot_loader=None) -> str | None:
    """Narrow shortcut for calendar questions only. Never dispatch mutations."""
    if re.fullmatch(
        r"(?:不是[，, ]*)?(?:你.{0,6}不知道|再查一?下|你确定|查清楚了吗|真的没有|漏了吧)[?？!！。 ]*",
        text,
    ):
        text = previous
    if "公告" in text or not TOPIC.search(text) or not WHEN.search(text) or OTHER.search(text):
        return None
    codes = list(dict.fromkeys(NUMERIC.findall(text)))
    if len(codes) == 1:
        return CALENDAR + ":" + codes[0]
    if not codes and re.search(
        r"监控|自选|全池|全部标的|下次分红状态|最近有哪|近期有哪", text
    ):
        return CALENDAR
    if not codes and snapshot_loader:
        names = set()
        for symbol, stock in (snapshot_loader().get("stocks_data") or {}).items():
            if not isinstance(stock, dict) or not NUMERIC.fullmatch(str(symbol)):
                continue
            name = stock.get("stock_name") or stock.get("name")
            if isinstance(name, str) and len(name) >= 2 and name in text:
                names.add(str(symbol))
        if len(names) == 1:
            return CALENDAR + ":" + names.pop()
    return None


def _codes(config, code):
    if code is None:
        return monitored_symbols(config)
    if not NUMERIC.fullmatch(code) and code not in monitored_symbols(config):
        raise ValueError("invalid distribution calendar symbol")
    return [code]


def _fetch(config, code, today, deadline, stopped):
    import pandas as pd

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0 or stopped():
            raise TimeoutError("calendar budget exhausted")
        return seconds

    try:
        resolver = DailyDividendEventResolver(config)
        settings = config.get("announcements") or {}
        resolver.timeout = min(
            remaining(), float(settings.get("distribution_timeout_seconds", LOOKUP_SECONDS))
        )
        result = resolver.public_schedule(
            {},
            pd.DataFrame({"stock_code": [code]}),
            as_of=today,
            before_read=remaining,
            include_ex_date_only=True,
        )
    except (ValueError, TypeError, TimeoutError, OSError):
        return [], False
    external = [
        c
        for c in result["coverage"]
        if c["source"] not in ("announcement", "stored_corporate_action")
    ]
    return result["events"], bool(
        external and all(c["status"] == "available" for c in external)
    )


def calendar(
    config: dict,
    snapshot: dict,
    now: datetime,
    *,
    code=None,
    refresh=False,
    stopped=lambda: False,
) -> dict:
    """Resolve cancellations and changes over the entire schedule before paging."""
    schedule = snapshot.get("dividend_schedule") or {}
    raw = schedule.get("events") or snapshot.get("dividend_events") or []
    codes = _codes(config, code)
    today = now.astimezone(ZONE).date()
    rows = [dict(r, checked_now=False) for r in raw if isinstance(r, dict)]
    checked = []
    if refresh and codes:
        deadline = time.monotonic() + LOOKUP_SECONDS

        def fetch(symbol):
            return _fetch(config, symbol, today, deadline, stopped)

        with ThreadPoolExecutor(
            max_workers=WORKERS, thread_name_prefix="public-dividend"
        ) as pool:
            for symbol, (fresh, verified) in zip(codes, pool.map(fetch, codes)):
                if verified:
                    checked.append(symbol)
                for r in fresh:
                    direct = r.get("source") not in (
                        "announcement",
                        "stored_corporate_action",
                    )
                    rows.append(dict(r, checked_now=direct and verified))
    fact = {"value": {"events": rows}, "status": "partial"}
    projected, _ = targets(
        {"stages": STAGES, "symbols": codes, "notify_at": "00:00"},
        {},
        {"facts": {PATH: fact}},
        now,
    )
    events = []
    for e in projected["events"]:
        cash = e.get("cash")
        currency = e.get("currency")
        event = {
            "code": e["code"],
            "date": e["date"],
            "stage": e["stage"],
            "ex_date": e["ex_date"],
            "payment_date": e["payment_date"],
            "checked_now": bool(e["checked_now"]),
            "source": e.get("source"),
            "published_at": e.get("published_at"),
        }
        if (
            type(cash) in (int, float)
            and math.isfinite(cash)
            and cash > 0
            and isinstance(currency, str)
            and re.fullmatch("[A-Z]{3}", currency)
        ):
            event.update(cash=cash, currency=currency)
        stock = (snapshot.get("stocks_data") or {}).get(e["code"]) or {}
        name = (
            stock.get("stock_name") or stock.get("name")
            if isinstance(stock, dict)
            else None
        )
        if isinstance(name, str) and re.fullmatch(r"[\w .()（）&-]{1,40}", name):
            event["name"] = name
        events.append(event)
    return {
        "today": today.isoformat(),
        "snapshot_date": schedule.get("as_of"),
        "scanned": len(raw),
        "scope_count": len(codes),
        "checked": checked,
        "total": len(events),
        "events": events,
        "complete": False,
    }


def preview(result: dict) -> dict:
    return {
        **result,
        "events": result["events"][:PREVIEW_ROWS],
        "more": result["total"] > PREVIEW_ROWS,
        "notice": "已全量筛选今天及以后，再截取展示。未覆盖不代表无分红。公开派息日不证明券商到账。",
    }


def render(result: dict) -> str:
    events = result["events"]
    today = result["today"]
    lines = []
    for row in events:
        day = row["date"]
        label = ("今天（" + day + "）") if day == today else day
        stage = "派息" if row["stage"] == "payment_date" else "除权除息"
        name = row["code"] + (" " + row["name"] if row.get("name") else "")
        unit = {
            "hk_dividend_schedule": "每股",
            "fund_distribution": "每份",
            "sgx_dividend_detail": "每份",
        }.get(row.get("source"), "每股/份")
        cash = f" · {unit} {row['cash']} {row['currency']}" if "cash" in row else ""
        suffix = "" if row["checked_now"] else "（已有记录，待复核）"
        lines.append(f"{label}　{name} {stage}{cash}{suffix}")
        if result["scope_count"] == 1:
            if (
                row["stage"] == "payment_date"
                and row.get("ex_date")
                and row["ex_date"] < today
            ):
                lines.append(f"除息日为 {row['ex_date']}。")
            if row["checked_now"] and row["source"] == "hk_dividend_schedule":
                lines.append("来源为 ET Net 港股派息日历。")
    if not lines:
        lines.append(
            f"截至 {today}，已查资料未列出今天或之后的分红日期，暂不能断定没有安排。"
        )
    if result.get("official"):
        from .official_lookup import render as render_official

        lines.append(render_official(result["official"]))
    if result.get("more"):
        lines.append(f"另有 {result['total'] - len(events)} 项，可按代码查询。")
    if (
        result["scope_count"] == 1
        and result["checked"]
        and events
        and all(e["checked_now"] for e in events)
    ):
        lines.append("实际到账时间以券商记录为准。")
        return "\n".join(lines)
    note = f"查询 {result['scope_count']} 只，{len(result['checked'])} 只取得最新公开日历。"
    if result.get("snapshot_date"):
        note += f"另核对了 {result['snapshot_date']} 的日报记录。"
    if result["scope_count"] > len(result["checked"]):
        note += "部分标的缺少实时覆盖。"
    lines.append(note + "派息日以公开计划为准，实际到账以券商记录为准。")
    return "\n".join(lines)
