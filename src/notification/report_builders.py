"""Shared event presentation and report readiness builders."""

from __future__ import annotations

import html as html_lib
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from itertools import groupby

import numpy as np
import pandas as pd

from ..data.announcement_fetcher import (
    ANNOUNCEMENT_SELECTION_VERSION,
    IMPORTANT_ANNOUNCEMENT_LIMIT,
    OTHER_ANNOUNCEMENT_LIMIT,
    announcement_display_window,
)
from ..data.fund_announcements import classify_fund_notice
from ..instruments.classifier import classify_instrument
from ..instruments.models import InstrumentType
from ..markets import _detect_fine_group


def _fmt(v, unit="", fmt_spec=".2f"):
    """安全格式化数值：None/pd.NA/NaN → "—"，数值 → 格式化。

    原则：绝不凭空造零。缺失数据和真实零值必须可区分。
    """
    if v is None:
        return "—"
    try:
        if pd.isna(v):
            return "—"
    except (TypeError, ValueError):
        pass
    if unit:
        return f"{v:{fmt_spec}}{unit}"
    return f"{v:{fmt_spec}}"


def _html_escape(value, default="—") -> str:
    """Escape notification data without collapsing real zeroes to a dash."""
    if value is None:
        return default
    try:
        if pd.isna(value):
            return default
    except (TypeError, ValueError):
        pass
    return html_lib.escape(str(value), quote=True)


def _safe_html_url(value) -> str:
    """Return an escaped http(s) URL or an empty string for unsafe input."""
    if value is None:
        return ""
    raw = str(value).strip()
    if raw.lower().startswith(("http://", "https://")):
        return html_lib.escape(raw, quote=True)
    return ""


def _event_number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if np.isfinite(number) else None


EVENT_CATEGORIES = (
    "重组并购与重大事项",
    "财报业绩",
    "分红派息",
    "股权融资与解禁",
    "例行披露",
    "其他",
)
EVENT_MARKETS = {"a_share": "A股", "hk": "港股", "us": "美股", "sg": "新加坡"}

# User-approved Q22 mapping for mainland funds only. These are the existing
# presentation category indexes, not new priorities or selection thresholds.
FUND_EVENT_CATEGORIES = {
    "distribution": 2,
    "periodic_report": 1,
    "annual_audit": 1,
    "unit_change": 3,
    "offering": 3,
    "unlock": 3,
    "related_transaction": 0,
    "holder_meeting": 4,
}


def _is_mainland_fund(code: str) -> bool:
    return (
        code.isdigit()
        and len(code) == 6
        and classify_instrument(code) != InstrumentType.EQUITY
    )


def _is_legal_opinion_document(item: dict) -> bool:
    """Q40–45: explicit Chinese legal document forms override display categories.

    Check each title/provider label separately: isolated lawyer/law/opinion
    words (or words split across fields) are not document-form evidence. This
    does not change acquisition eligibility, selection, or English form rules.
    """
    simplified = str.maketrans("師務見書", "师务见书")
    for field in ("title", "category", "type"):
        text = str(item.get(field) or "").translate(simplified)
        # Do not connect a lawyer mention to another document across clauses
        # or combined provider labels (e.g. "律师参与... / 保荐机构意见书").
        if "法律意见书" in text or re.search(
            r"律师(?:事务所)?[^。；;，,、/|\\\r\n]*意见书", text
        ):
            return True
    return False


def _fund_event_category(item: dict, code: str) -> tuple[int, str] | None:
    """Use the acquisition policy's kind, without changing other instruments.

    The enclosing announcement group supplies the instrument identity, including
    for older rows without stock_code. Do not mutate the original source record
    or apply a second acquisition filter in this presentation layer.
    """
    if not _is_mainland_fund(code):
        return None
    kind = classify_fund_notice({**item, "stock_code": code}).kind
    category = FUND_EVENT_CATEGORIES.get(kind)
    if category is None:
        return None
    # Meetings stay individual rows, never the two legacy routine merge kinds.
    return category, EVENT_CATEGORIES[category]


def _event_category(item):
    """Specific filing forms win over incidental words such as annual/dividend."""
    title = str(item.get("title") or "").lower()
    source = " ".join(str(item.get(key) or "") for key in ("category", "type")).lower()
    routine_forms = (
        ("翌日披露", ("翌日披露", "next day disclosure", "next-day disclosure")),
        ("证券变动月报表", ("月報表", "月报表", "monthly return")),
        ("业绩说明会", ("业绩说明会", "業績說明會", "earnings call")),
        (
            "投票结果",
            ("投票表决结果", "投票表決結果", "投票结果", "投票結果", "voting results"),
        ),
    )
    for label, words in routine_forms:
        if any(word in title or word in source for word in words):
            return 4, label
    rules = (
        (
            0,
            (
                "重组",
                "重組",
                "收购",
                "收購",
                "并购",
                "併購",
                "合并",
                "合併",
                "控制权",
                "控制權",
                "重大资产",
                "重大資產",
                "关联交易",
                "關連交易",
                "merger",
                "acquisition",
                "restructuring",
                "material agreement",
            ),
        ),
        (
            2,
            (
                "分红",
                "分紅",
                "派息",
                "股息",
                "权益分派",
                "權益分派",
                "利润分配",
                "利潤分配",
                "dividend",
                "distribution",
            ),
        ),
        (
            3,
            (
                "定增",
                "增发",
                "增發",
                "配售",
                "解禁",
                "回购",
                "回購",
                "增持",
                "减持",
                "減持",
                "repurchase",
                "buyback",
                "placing",
                "lock-up",
            ),
        ),
        (
            1,
            (
                "季度报告",
                "季度報告",
                "季度财务",
                "季度財務",
                "年度报告",
                "年度報告",
                "年报",
                "年報",
                "季报",
                "季報",
                "中期报告",
                "中期報告",
                "半年度报告",
                "半年度報告",
                "季度业绩",
                "季度業績",
                "年度业绩",
                "年度業績",
                "中期业绩",
                "中期業績",
                "業績公佈",
                "业绩预告",
                "業績預告",
                "业绩快报",
                "業績快報",
                "盈利预警",
                "盈利預警",
                "10-k",
                "10-q",
                "20-f",
                "40-f",
                "n-csr",
                "n-csrs",
                "quarterly results",
                "annual results",
                "annual report",
                "full yearly results",
                "interim results",
                "earnings",
                "financial statements",
                "产销快报",
                "產銷快報",
                "经营数据",
                "經營數據",
                "operating results",
            ),
        ),
        (
            4,
            (
                "通函",
                "投票表决",
                "投票表決",
                "投票结果",
                "投票結果",
                "会议通知",
                "會議通告",
                "业绩说明会",
                "業績說明會",
                "circular",
                "notice of meeting",
                "voting results",
            ),
        ),
    )
    # Reliable provider categories take precedence; generic categories fall back to titles.
    for text in (source, title):
        for category, words in rules:
            if any(word in text for word in words):
                return category, EVENT_CATEGORIES[category]
    return 5, "其他"


def _event_date(value):
    if value is None or not isinstance(value, (str, date, pd.Timestamp)):
        return None
    try:
        day = pd.Timestamp(value)
        if pd.isna(day):
            return None
        if day.tzinfo is not None:
            day = day.tz_convert("Asia/Shanghai")
        return day.date()
    except (ValueError, TypeError, OverflowError):
        return None


def group_daily_event_rows(events):
    """Category groups preserve the shared cross-market date order."""
    for _, rows in groupby(
        events,
        key=lambda row: (row["priority"], row["category"]),
    ):
        rows = list(rows)
        first = rows[0]
        yield {
            "category": first["category_label"],
            "rows": rows,
        }


def _event_cash_text(value):
    """Format the supplied amount without display rounding or float conversion."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not amount.is_finite():
        return None
    if amount == 0:
        return "0"
    text = format(amount, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _event_source_links(item):
    """Keep every supplied source URL and its explicit component reference."""
    urls = item.get("source_urls")
    urls = list(urls) if isinstance(urls, (list, tuple)) else []
    refs = {}
    for component in item.get("components") or []:
        if not isinstance(component, dict):
            continue
        url = html_lib.unescape(_safe_html_url(component.get("source_url")))
        if url:
            urls.append(url)
            ref = str(component.get("ref") or "")
            refs.setdefault(url, [])
            if ref and ref not in refs[url]:
                refs[url].append(ref)
    urls.append(item.get("source_url") or item.get("url"))
    links, seen = [], set()
    for raw in urls:
        url = html_lib.unescape(_safe_html_url(raw))
        if not url or url in seen:
            continue
        seen.add(url)
        for ref in refs.get(url) or [""]:
            links.append({"url": url, "ref": ref})
    return links


def daily_event_display_rows(row):
    """Plain display facts shared by HTML, TeX and both Bot channels.

    A routine summary is positioned at its latest member date; all members keep
    their full identity and links. Display lines do not affect event counting.
    """
    members = row.get("members") or [row]
    entries = []
    if len(members) > 1:
        entries.append((row, f"{row['kind']} · {len(members)}份", []))
    entries.extend(
        (
            member,
            member["title"],
            member.get("source_links", _event_source_links(member)),
        )
        for member in members
    )
    result = []
    for member, title, links in entries:
        code = str(member.get("code") or "")
        codes = member.get("codes") or [code]
        names = member.get("names") or {code: member.get("name") or code}
        market = member.get("market_label") or EVENT_MARKETS.get(
            _detect_fine_group(code), "其他"
        )
        result.append(
            {
                "date": member.get("date") or "日期待确认",
                "detail": " · ".join(
                    (
                        market,
                        "/".join(codes),
                        "/".join(names.get(c) or c for c in codes),
                        title,
                    )
                ),
                "source_links": links,
            }
        )
    return result


def _merge_fund_document_rows(events):
    """Merge selected mainland fund documents, never selection slots or N.

    Only an exact title, full HTML-unescaped URL and valid date establish shared
    evidence. ``codes``/``names`` describe one document, unlike routine ``members``
    which count separate documents. Existing per-instrument dedup stays upstream.
    """
    result, documents = [], {}
    for row in events:
        if (
            row["priority"] != 3
            or not _is_mainland_fund(row["code"])
            or not row["url"]
            or not _event_date(row["date"])
        ):
            result.append(row)
            continue
        url = html_lib.unescape(row["url"])
        key = (row["title"], url, row["date"])
        target = documents.get(key)
        if target is None:
            documents[key] = row
        elif row["code"] not in target.get("codes", [target["code"]]):
            names = dict(target.get("names") or {target["code"]: target["name"]})
            names[row["code"]] = row["name"]
            # The lowest code supplies the representative row, independent of
            # directory iteration order. Every participating identity is retained.
            if row["code"] < target["code"]:
                target.update(row)
            target.update(
                codes=sorted(names),
                names={code: names[code] for code in sorted(names)},
                url=url,
                source_links=[{"url": url, "ref": ""}],
            )
            continue
        result.append(row)
    return result


def build_daily_event_rows(
    announcements,
    placements,
    stock_data,
    dividend_events=None,
    *,
    as_of=None,
    config=None,
):
    """Share the complete, ordered event feed across report channels."""
    events = []
    row_map = (
        {str(row.get("stock_code", "")): row for _, row in stock_data.iterrows()}
        if stock_data is not None and hasattr(stock_data, "iterrows")
        else {}
    )
    seen_fund_dividends = []
    for item in dividend_events or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status", "") or "")
        if status not in {"未除权", "已除权未派息"}:
            continue
        code = str(item.get("code", "") or "").strip()
        if _is_mainland_fund(code):
            # Only identical source records establish a duplicate here. Comparing
            # all fields preserves distinct sources, event IDs, dates, currencies
            # and amounts; no rounded display text or nearby-date inference.
            if item in seen_fund_dividends:
                continue
            seen_fund_dividends.append(item)
        ex_date = str(item.get("ex_date", "") or "")
        payment_date = str(item.get("payment_date", "") or "")
        cash_per_share = _event_cash_text(item.get("cash_per_share"))
        currency = str(item.get("currency", "") or "").strip().upper()
        amount = (
            f"每股/份现金 {currency + ' ' if currency else ''}{cash_per_share}"
            if cash_per_share is not None
            else "金额待公告"
        )
        schedule = f"除权 {ex_date or '待确认'}"
        if payment_date:
            schedule += f" · 派息 {payment_date}"
        events.append(
            {
                "date": ex_date,
                "code": code,
                "kind": status,
                "title": f"{amount} · {schedule}",
                "url": html_lib.unescape(_safe_html_url(item.get("source_url"))),
                "source_links": _event_source_links(item),
                "category": 2,
                "priority": 0 if status == "已除权未派息" else 1,
            }
        )
    _, _, cutoff = announcement_display_window(config, as_of)
    seen = set()
    for code, items in (announcements or {}).items():
        for item in items or []:
            if isinstance(item, dict):
                published = _event_date(item.get("published_at")) or _event_date(
                    item.get("date")
                )
                date = published.isoformat() if published else ""
                if published is not None and published < cutoff:
                    continue
                title = str(item.get("title", "未命名公告") or "未命名公告")
                url = html_lib.unescape(_safe_html_url(item.get("url")))
                if _is_legal_opinion_document(item):
                    category, subtype = 5, "其他"
                else:
                    fund_category = _fund_event_category(item, str(code))
                    category, subtype = (
                        fund_category
                        if fund_category is not None
                        else _event_category(item)
                    )
            else:
                date, title, url = "", str(item), ""
                category, subtype = 5, "其他"
            identity = (str(code), date, url or title)
            if identity in seen:
                continue
            seen.add(identity)
            events.append(
                {
                    "date": date,
                    "code": str(code),
                    "kind": subtype,
                    "title": title,
                    "url": url,
                    "source_links": [{"url": url, "ref": ""}] if url else [],
                    "category": category,
                    "priority": 3,
                }
            )
    for code, item in (placements or {}).items():
        if not isinstance(item, dict):
            continue
        unlock_date = str(item.get("unlock_date", "") or "")
        issue_num = _event_number(item.get("issue_num"))
        issue_price = _event_number(item.get("issue_price"))
        pct_of_total = _event_number(item.get("pct_of_total"))
        issue_num_text = _fmt(
            issue_num / 1e8 if issue_num is not None else None,
            "亿股",
            ".2f",
        )
        events.append(
            {
                "date": unlock_date,
                "code": str(code),
                "kind": "未解禁定增",
                "title": (
                    f"{issue_num_text} · "
                    f"占总股本 {_fmt(pct_of_total, '%', '.2f')} · "
                    f"定增价 {_fmt(issue_price, '元', '.2f')} · "
                    f"解禁 {unlock_date or '待确认'}"
                ),
                "url": "",
                "source_links": [],
                "category": 3,
                "priority": 2,
            }
        )
    for event in events:
        event["category_label"] = (
            event["kind"]
            if event["priority"] < 3
            else EVENT_CATEGORIES[event["category"]]
        )
        event["market"] = _detect_fine_group(event["code"])
        event["market_label"] = EVENT_MARKETS[event["market"]]
        raw_name = row_map.get(event["code"], {}).get("stock_name")
        event["name"] = (
            str(raw_name).strip()
            if isinstance(raw_name, str) and raw_name.strip()
            else event["code"]
        )
    events = _merge_fund_document_rows(events)
    events.sort(
        key=lambda row: (
            row["priority"],
            row["category"],
            not bool(_event_date(row["date"])),
            -(_event_date(row["date"]).toordinal() if _event_date(row["date"]) else 0),
            row["code"],
            row["title"],
            row["url"],
        )
    )
    combined, routine = [], {}
    for row in events:
        if (
            "codes" not in row
            and row["category"] == 4
            and row["kind"] in {"翌日披露", "证券变动月报表"}
        ):
            key = (row["market"], row["code"], row["kind"])
            if key in routine:
                routine[key]["members"].append(row)
                continue
            row = {**row, "members": [row]}
            routine[key] = row
        combined.append(row)
    return combined


def _display_truncation_count(state):
    """Validate the saved selection contract; never consult current config/rows."""
    if state.get("selection_count_version") != ANNOUNCEMENT_SELECTION_VERSION:
        return None
    keys = (
        "selection_input_count",
        "eligible_count",
        "pre_display_candidate_count",
        "display_candidate_count",
        "undated_candidate_count",
        "display_excluded_count",
        "display_invalid_date_count",
        "display_future_count",
        "selection_duplicate_count",
        "selection_policy_rejected_count",
        "important_count",
        "other_count",
        "important_undated_count",
        "other_undated_count",
        "selection_candidate_count",
        "selection_undated_count",
        "returned_count",
        "returned_undated_count",
        "display_truncated_count",
        "truncated_count",
    )
    if any(type(state.get(k)) is not int or state[k] < 0 for k in keys):
        return None
    months = state.get("display_lookback_months")
    if not isinstance(state.get("display_as_of"), str):
        return None
    try:
        _, _, cutoff = announcement_display_window(
            {"report": {"events": {"announcement_lookback_months": months}}},
            state["display_as_of"],
        )
    except (TypeError, ValueError):
        return None
    if state.get("display_cutoff") != cutoff.isoformat():
        return None
    important, other = state["important_count"], state["other_count"]
    branch = "important" if important else "other" if other else "none"
    limit = IMPORTANT_ANNOUNCEMENT_LIMIT if important else OTHER_ANNOUNCEMENT_LIMIT
    candidates = important if important else other
    important_undated = state["important_undated_count"]
    other_undated = state["other_undated_count"]
    undated = important_undated if important else other_undated
    dated_candidates = candidates - undated
    returned = state["returned_count"]
    returned_undated = state["returned_undated_count"]
    count = state["display_truncated_count"]
    if (
        state.get("selection_branch") != branch
        or type(state.get("selection_limit")) is not int
        or state["selection_limit"] != limit
        or state["selection_candidate_count"] != candidates
        or important_undated > important
        or other_undated > other
        or state["undated_candidate_count"] != important_undated + other_undated
        or state["selection_undated_count"] != undated
        or returned != min(limit, candidates)
        or returned_undated != min(undated, max(0, limit - dated_candidates))
        or count != dated_candidates - (returned - returned_undated)
        or state["truncated_count"] != count
        or state["display_candidate_count"]
        != important + other - state["undated_candidate_count"]
        or state["display_invalid_date_count"] > state["undated_candidate_count"]
        or state["pre_display_candidate_count"]
        != (
            state["display_candidate_count"]
            + state["display_excluded_count"]
            + state["undated_candidate_count"]
            + state["display_future_count"]
        )
        or state["selection_input_count"]
        != (
            state["pre_display_candidate_count"]
            + state["selection_duplicate_count"]
            + state["selection_policy_rejected_count"]
        )
        or state["eligible_count"] != state["selection_input_count"]
    ):
        return None
    return count


def build_fund_announcement_notes(diagnostics) -> list[str]:
    """Project supplied collection evidence; never fetch or reclassify notices.

    Only versioned, internally consistent window/branch counters establish N.
    Old sessions remain readable, but old pre-display counts never become new N.
    Missing diagnostics produce neither a number nor an invented coverage gap.
    Returns plain text so each renderer applies its own escaping exactly once.
    """
    if not isinstance(diagnostics, dict):
        return []
    notes = []
    for raw_code, state in sorted(diagnostics.items(), key=lambda pair: str(pair[0])):
        code = str(raw_code).strip()
        if not _is_mainland_fund(code) or not isinstance(state, dict):
            continue
        if state.get("scope", "mainland_fund") != "mainland_fund":
            continue
        source = {"sse": "上交所", "cninfo": "巨潮"}.get(
            str(state.get("source") or ""), "来源未确认"
        )
        if state.get("available") is False or (
            state.get("available") is True and state.get("complete") is False
        ):
            # The fetcher records "ExceptionClass: detail". Show the class only;
            # arbitrary provider response bodies are not report content.
            error_type = " ".join(
                str(state.get("error") or "").partition(":")[0].split()
            )
            notes.append(
                f"{code} · {source}：采集失败/覆盖不完整"
                f"（错误类型：{error_type or '未知错误类型'}）。"
            )
            continue
        count = _display_truncation_count(state)
        if (
            state.get("available") is True
            and state.get("complete") is True
            and state.get("status") == "ok"
            and state.get("selection_applied") is True
            and not state.get("error")
            and count is not None
            and count > 0
        ):
            notes.append(
                f"{code} · {source}：另有 {count} 条通过白名单、采集与展示窗口的公告，"
                "因条数上限未列入本次公告结果。"
            )
    return notes


def _announcement_issues(diagnostics: object) -> dict[str, str]:
    """Only explicit coverage failures count. Never expose raw upstream errors."""
    if not isinstance(diagnostics, dict):
        return {}
    return {
        str(code).strip(): "公告采集失败或覆盖不完整"
        for code, state in diagnostics.items()
        if isinstance(state, dict)
        and state.get("scope") in ("security", "mainland_fund")
        and (
            state.get("available") is False
            or (state.get("available") is True and state.get("complete") is False)
        )
    }


def build_announcement_notes(diagnostics: object) -> list[str]:
    notes = build_fund_announcement_notes(diagnostics)
    for code, reason in sorted(_announcement_issues(diagnostics).items()):
        if not _is_mainland_fund(code):
            notes.append(f"{code} · {reason}，无法据此判断没有公告。")
    return notes


def build_daily_events_text(session, stock_data=None) -> str:
    """Use the same event rows as email, without silently truncating the feed."""
    rows = build_daily_event_rows(
        getattr(session, "announcements", None),
        getattr(session, "placements", None),
        stock_data,
        getattr(session, "dividend_events", None),
        as_of=getattr(session, "created_at", None),
        config=getattr(session, "config", None),
    )
    lines = []
    for group in group_daily_event_rows(rows):
        lines.append(_html_escape(group["category"]))
        for row in group["rows"]:
            for display in daily_event_display_rows(row):
                lines.append(_html_escape(display["date"] + " · " + display["detail"]))
                for link in display["source_links"]:
                    label = "原文" + (f" · {link['ref']}" if link["ref"] else "")
                    lines.append(_html_escape(label + "：" + link["url"]))
    lines.extend(
        _html_escape(note)
        for note in build_announcement_notes(
            getattr(session, "announcement_diagnostics", None)
        )
    )
    return "\n".join(lines)


def report_data_readiness(session) -> dict:
    """One readiness projection for execution receipts and report renderers."""
    config = getattr(session, "config", {})
    if not isinstance(config, dict) or "stocks" not in config:
        return {"status": "not_applicable"}
    expected = {
        str(stock.get("code", "") if isinstance(stock, dict) else stock).strip()
        for stock in config.get("stocks", [])
    }
    data = getattr(session, "stocks_data", {}) or {}
    available = set(data) if isinstance(data, dict) else set()
    missing = sorted(expected - available)
    errors = getattr(session, "errors", []) or []
    analysis_issues = {}
    quality = getattr(session, "report_quote_quality", None)
    quotes = quality.get("quotes", {}) if isinstance(quality, dict) else {}
    quote_issues = {
        code: quotes.get(code, {}).get("quote_reason") or "缺少报价质量判定"
        for code in expected
        if quotes.get(code, {}).get("quote_status", "unavailable") == "unavailable"
        or quotes.get(code, {}).get("quote_missing_fields")
    }
    announcement_issues = _announcement_issues(
        getattr(session, "announcement_diagnostics", None)
    )
    schedule = getattr(session, "dividend_schedule", None)
    dividend_issues = []
    if isinstance(schedule, dict) and isinstance(schedule.get("coverage"), list):
        for item in schedule["coverage"]:
            if isinstance(item, dict) and item.get("status") != "available":
                dividend_issues.append(
                    {"code": item.get("code"), "source": item.get("source")}
                )
            elif not isinstance(item, dict):
                dividend_issues.append({"code": None, "source": "dividend_schedule"})
    if schedule and not dividend_issues and (
        not isinstance(schedule, dict) or schedule.get("status") != "available"
    ):
        dividend_issues.append({"code": None, "source": "dividend_schedule"})
    return {
        "dividend_issues": dividend_issues,
        "status": "not_ready"
        if missing or errors or quote_issues or announcement_issues or dividend_issues
        else "ready",
        "announcement_issues": announcement_issues,
        "expected_codes": sorted(expected),
        "available_codes": sorted(available),
        "missing_codes": missing,
        "error_count": len(errors),
        "analysis_issues": analysis_issues,
        "quote_issues": quote_issues,
        "quote_as_of": quality.get("as_of") if isinstance(quality, dict) else None,
        "quote_counts": quality.get("counts", {}) if isinstance(quality, dict) else {},
    }
