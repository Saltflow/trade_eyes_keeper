"""Explicit private research topics and comparisons of admitted XBorder prices."""

from __future__ import annotations

import math
import re
from datetime import datetime

from .filings import report_kind
from .snapshots import select

REPORT = "财报"
MAJOR = "重大公告"
VALUE = "估值变化"
TOPICS = (REPORT, MAJOR, VALUE)


def normalize_topics(text: str) -> str:
    requested = set(text.split())
    if not requested or requested.difference(TOPICS):
        raise ValueError("invalid_topics")
    return " ".join(name for name in TOPICS if name in requested)


# Explicit disclosure families only. No body extraction, arbitrary title
# interpolation into outgoing messages, or inference from a price movement.
MAJOR_TITLES = (
    ("重大资产重组", r"重大[资資][产產]重[组組]|MAJORRESTRUCTURING"),
    (
        "重大收购或出售",
        r"重大(?:收[购購]|出售|[资資][产產]出售)|非常重大(?:收[购購]|出售)|MAJOR(?:ACQUISITION|DISPOSAL)",
    ),
    ("重大合同", r"重大(?:合同|合[约約])|MATERIALCONTRACT"),
    ("重大诉讼或仲裁", r"重大(?:[诉訴][讼訟]|仲裁)|MATERIALLITIGATION"),
    ("业绩预告或预警", r"[业業][绩績][预預]告|盈利警告|盈警|PROFITWARNING"),
    ("退市风险", r"退市[风風][险險]|取消上市地位|DELISTING"),
)


def disclosure_kind(row: dict, source: str, topics: set[str]) -> str:
    report = report_kind(row, source)
    if report:
        return report if REPORT in topics else ""
    if MAJOR not in topics:
        return ""
    if source == "sec":
        form = str(row.get("form") or row.get("type") or "").strip().upper()
        return "重大事项（8-K）" if form == "8-K" else ""
    title = re.sub(r"\s+", "", str(row.get("title") or "")).upper()
    return next(
        (kind for kind, pattern in MAJOR_TITLES if re.search(pattern, title)), ""
    )


def latest_point(jobs, scope: str, symbol: str, at: datetime) -> dict | None:
    """Use the same package, receipt, source freshness and model checks as Pi."""
    view = jobs.snapshots.latest(scope, symbol, jobs.runner.fingerprint(), at)
    if (
        not view
        or view.get("reference")
        or "fund" in view
        or "profile_id" in view
        or view["identity"]["symbol"] != symbol
        or view["currency"] != view["identity"]["currency"]
    ):
        return None
    item = select(view, {})
    if item["state"] != "ready" or item.get("gaps") or item.get("error"):
        return None
    base = item["scenarios"]["base"]
    prices = base["hurdle_prices_quote"]
    if not prices or not all(
        type(value) in (int, float) and math.isfinite(value) and value > 0
        for value in prices.values()
    ):
        return None
    # A filing job already delivers its own summary. Its output may update
    # the comparison baseline but cannot initiate another event.
    with jobs.store.connection() as db:
        run = db.execute(
            """SELECT r.source FROM valuation_snapshots s JOIN execution_runs r
               ON r.id=s.run WHERE s.scope=? AND s.id=? AND s.symbol=?""",
            (scope, item["snapshot_id"], symbol),
        ).fetchone()
    if not run:
        return None
    return {
        "id": item["snapshot_id"],
        "at": item["published_at"],
        "date": item["quote_as_of"],
        "filing": run[0] == "filing",
        "currency": item["currency"],
        "basis": [item["value_kind"], item["valuation_basis"], base["cash_flow_basis"]],
        "prices": prices,
    }


def price_change(before: dict | None, after: dict, started: float) -> bool:
    """Compare actual XBorder outputs only, never quote, run ID or timestamps."""
    published = datetime.fromisoformat(after["at"])
    return bool(
        before
        and not after["filing"]
        and published.timestamp() >= started
        and published >= datetime.fromisoformat(before["at"])
        and before["id"] != after["id"]
        and before["currency"] == after["currency"]
        and before["basis"] == after["basis"]
        and before["prices"].keys() == after["prices"].keys()
        and before["prices"] != after["prices"]
    )


def change_summary(symbol: str, before: dict, after: dict) -> str:
    lines = [
        f"{symbol} · XBorder 估值变化",
        f"基准情景（{after['currency']}/股），报价日期 {before['date']} → {after['date']}。",
    ]
    for key, value in sorted(after["prices"].items(), key=lambda pair: float(pair[0])):
        old = before["prices"][key]
        if old != value:
            lines.append(f"要求收益率 {float(key):.1%}　{old} → {value}")
    lines.append(f"可回复「读取 {symbol} 原版报告并说明数据时点」。")
    return "\n".join(lines)
