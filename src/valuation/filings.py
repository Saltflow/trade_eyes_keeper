"""Bounded issuer disclosure checks. No LLM or document-body execution."""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime

from zoneinfo import ZoneInfo

from ..triggers.announcement_collection import SOURCE_ZONES, source_window
from ..triggers.announcement_dependencies import AnnouncementQuery
from ..triggers.announcement_fetch_adapter import make_fetch
from ..triggers.announcement_rule_schema import canonical_symbol
from .identity import resolve

SOURCES = {"A": "cninfo", "HK": "hkex", "US": "sec"}
# One bounded metadata check. Eight pages is the strict fetcher's default.
REQUEST_SECONDS = 45


def report_kind(row: dict, source: str) -> str:
    """Only periodic statements. Exclude board notices, previews and summaries."""
    if source == "sec":
        form = str(row.get("form") or row.get("type") or "").upper().strip()
        return {"10-K": "年报", "20-F": "年报", "40-F": "年报", "10-Q": "季报"}.get(
            form, ""
        )
    title = re.sub(r"\s+", "", str(row.get("title") or "")).upper()
    if re.search(
        "摘要|公告|预告|預告|快报|快報|提示|意见|意見|取消|更正|延期|董事|審議|审议|通知|關於|关于|ESG|社会责任|環境|社会及管治|NOTICE|ANNOUNCEMENT|SUMMARY|PROXY",
        title,
    ):
        return ""
    for label, pattern in (
        ("半年报", r"(?:半年度|中期|中期業績)報告|半年度报告|中期报告|INTERIMREPORT"),
        ("季报", r"(?:第?[一二三四1234]季(?:度)?|季度)(?:报告|報告)|QUARTERLYREPORT"),
        ("年报", r"(?:年年度|年度)(?:报告|報告)|\d{4}年[报報]|ANNUALREPORT"),
    ):
        if re.search(
            "(?:"
            + pattern
            + r")(?:20\d\d(?:[-/]\d{2,4})?|[（(](?:全文|中文版|修订版|修訂版)[）)])?$",
            title,
        ):
            return label
    return ""


class _Bounded:
    def __init__(self, fetcher, cancelled):
        self.fetcher, self.cancelled = fetcher, cancelled

    def fetch_announcements_status(self, *args, **kwargs):
        return self.fetcher.fetch_announcements_status(
            *args,
            **kwargs,
            cancelled=self.cancelled,
            deadline=time.monotonic() + REQUEST_SECONDS,
        )


def disclosures(
    fetcher, symbol: str, at: datetime, cancelled, *, classify=report_kind
) -> list[dict]:
    identity = resolve(symbol)
    market = identity["market"]
    source = SOURCES[market]
    code = canonical_symbol(identity["quote_code"])
    start, end = source_window(source, at)
    plan = AnnouncementQuery(source, code, market, "company", (), ())
    adapter = make_fetch(_Bounded(fetcher, cancelled), queries=(plan,), observed_at=at)
    result = adapter([code], start, end)[code]
    if result.get("coverage_status") != "complete":
        raise ValueError("incomplete_disclosures")
    events = {}
    for row in result["items"]:
        kind = classify(row, source)
        if not kind:
            continue
        day = row["publication_date"]
        if not start.isoformat() <= day <= end.isoformat():
            continue
        # The same filing may be published as multiple languages or formats.
        # One research run per issuer, source date and report family covers them.
        key = hashlib.sha256(f"{symbol}|{source}|{day}|{kind}".encode()).hexdigest()
        events[key] = {
            "key": key,
            "day": day,
            "kind": kind,
            "source": source,
            "published": row.get("published_at"),
        }
    return sorted(events.values(), key=lambda e: (e["day"], e["kind"]))


def newer_than_subscription(event: dict, started: float) -> bool:
    if event["published"]:
        return datetime.fromisoformat(event["published"]).timestamp() >= started
    zone = ZoneInfo(SOURCE_ZONES[event["source"]])
    return event["day"] >= datetime.fromtimestamp(started, zone).date().isoformat()
