"""Read-only issuer checks for authenticated conversations, using the strict directory."""

from __future__ import annotations

import re
import time
from datetime import datetime
from urllib.parse import urlsplit

from zoneinfo import ZoneInfo

from ...data.announcement_fetcher import (
    AnnouncementFetcher,
    _is_dividend_announcement,
    announcement_display_window,
)
from ...triggers.announcement_collection import SOURCE_ZONES
from ...triggers.announcement_dependencies import AnnouncementQuery
from ...triggers.announcement_fetch_adapter import _legacy_route, make_fetch
from ...triggers.announcement_rule_schema import canonical_symbol
from ...triggers.facts import monitored_symbols
from .dividend_calendar import OTHER, TOPIC

# Unlike a calendar lookup this includes issuer discovery, paginated
# directories and secondary-language links. Bound all reads to one ordinary
# assistant request interval, inside the conversation worker deadline.
DIRECTORY_SECONDS = 60
PREFIX = "official:"
NAMES = {
    "cninfo": "巨潮资讯",
    "sse": "上交所",
    "hkex": "港交所",
    "sec": "美国 SEC",
    "sgx": "新交所",
}
HOSTS = {
    "cninfo": "cninfo.com.cn",
    "sse": "sse.com.cn",
    "hkex": "hkexnews.hk",
    "sec": "sec.gov",
    "sgx": "sgx.com",
}
TOPICS = {"q3": "三季报", "cash": "分红相关公告", "all": "公告"}
# Three short references keep a Feishu reply readable. data_read retains all pages.
PREVIEW = 3
QUESTION = re.compile(r"公告|披露|三季报|第三季度報告|第三季度报告|财报|年报|季报")
EXCLUDE = re.compile(
    r"分析|怎么看|解读|原文|附件|下载|业绩如何|总结|摘要|上月|去年|上周|为什么|多少|今天|昨天|20\d\d年|开启|关闭|关注|新增|监控我"
)
TICKER = re.compile(
    r"(?<![a-zA-Z0-9])(?:[a-zA-Z][a-zA-Z0-9.-]*|\d{5,6})(?![a-zA-Z0-9])"
)
FOLLOWUP = re.compile(
    r"(?:不是[，, ]*)?(?:再查一?下|查下公告|你确定|真的没有|漏了吧|你.{0,6}不知道)[?？!！。 ]*"
)


def query(text: str, previous: str, config: dict, snapshot: dict) -> str | None:
    if FOLLOWUP.fullmatch(text):
        text = previous
    if OTHER.search(text.replace("第三季度报告", "三季报")) or EXCLUDE.search(text):
        return None
    if not QUESTION.search(text) and not TOPIC.search(text):
        return None
    pool = set(monitored_symbols(config))
    tokens = {t.upper().replace(".", "-") for t in TICKER.findall(text)}
    codes = tokens & pool
    if any(t not in pool for t in tokens):
        return None
    for code, item in (snapshot.get("stocks_data") or {}).items():
        if code in pool and isinstance(item, dict):
            name = item.get("stock_name") or item.get("name")
            if isinstance(name, str) and len(name) > 1 and name in text:
                codes.add(code)
    if len(codes) != 1:
        return None
    code = codes.pop()
    if TOPIC.search(text) and not QUESTION.search(text):
        return "dividend:upcoming:" + code
    if re.search("财报|年报|半年报|季报", text) and "三季报" not in text:
        return None
    topic = (
        "cash"
        if TOPIC.search(text)
        else "q3"
        if re.search("三季报|第三季度", text)
        else "all"
    )
    return PREFIX + topic + ":" + code


def _link(raw: str, source: str) -> str:
    try:
        url = urlsplit(raw)
        host = url.hostname or ""
        if (
            url.scheme in ("http", "https")
            and not url.username
            and not url.password
            and (host == HOSTS[source] or host.endswith("." + HOSTS[source]))
            and not re.search(r"[\s<>]", raw)
        ):
            return raw
    except ValueError:
        pass
    return ""


def lookup(config: dict, code: str, at: datetime, stopped) -> dict:
    if code not in monitored_symbols(config):
        raise ValueError("仅可查证监控池标的")
    symbol = canonical_symbol(code)
    source = _legacy_route(symbol)
    if source not in NAMES:
        raise ValueError("不支持该标的的官方公告源")
    end, _, start = announcement_display_window(
        config, at.astimezone(ZoneInfo(SOURCE_ZONES[source])).date()
    )
    deadline = time.monotonic() + DIRECTORY_SECONDS

    class Direct:
        def fetch_announcements_status(self, *args, **kwargs):
            return AnnouncementFetcher(config).fetch_announcements_status(
                *args,
                **kwargs,
                deadline=deadline,
                cancelled=stopped,
                source_recheck=True,
            )

    plan = AnnouncementQuery(source, symbol, "", "", (), ())
    adapter = make_fetch(Direct(), queries=(plan,), observed_at=at)
    response = adapter([symbol], start, end)[symbol]
    items = []
    complete = response["coverage_status"] == "complete"
    for row in response["items"]:
        day = row["publication_date"]
        title = " ".join(str(row.get("title") or "").split())
        if not title or not start.isoformat() <= day <= end.isoformat():
            complete = False
            continue
        items.append(
            {
                "date": day,
                "title": title[:240],
                "url": _link(str(row.get("url") or ""), source),
                "cash": _is_dividend_announcement(
                    {**row, "exchange": source, "stock_code": code}
                ),
                "q3": bool(
                    re.search(
                        r"三季报|第三季|三季度|Q3|THIRD QUARTER", title, re.IGNORECASE
                    )
                ),
            }
        )
    return {
        "code": code,
        "source": NAMES[source],
        "start": start.isoformat(),
        "end": end.isoformat(),
        "observed_at": at.isoformat(),
        "complete": complete,
        "items": sorted(items, key=lambda r: r["date"], reverse=True),
    }


def select(result: dict, topic: str) -> dict:
    if topic not in TOPICS:
        raise ValueError("未知公告主题")
    items = [r for r in result["items"] if topic == "all" or r[topic]]
    return {**result, "topic": TOPICS[topic], "items": items, "matches": len(items)}


def preview(result: dict) -> dict:
    return {**result, "items": result["items"][:PREVIEW]}


def render(result: dict) -> str:
    lines = [
        f"{result['code']} · {result['source']} {result['start']} 至 {result['end']}"
    ]
    if not result["complete"]:
        lines.append("本次未取得完整公告目录，不能判断是否还有披露。")
    if result["matches"]:
        lines.append(
            f"标题匹配{result['topic']} {result['matches']} 条，以下按最新日期列示。"
        )
        for item in result["items"][:PREVIEW]:
            lines.append(item["date"] + "　" + item["title"])
            if item["url"]:
                lines.append(item["url"])
        lines.append("仅核对公告目录，具体安排以原文为准。")
    elif result["complete"]:
        lines.append(
            f"这段时间的目录中未见匹配{result['topic']}的标题，不能排除其他标题或更早披露。"
        )
    return "\n".join(lines)
