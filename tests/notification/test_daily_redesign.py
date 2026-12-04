"""Report presentation contracts; synthetic fixtures never contact a provider."""

from copy import deepcopy
from types import SimpleNamespace

import pandas as pd
import pytest
from bs4 import BeautifulSoup

from src.notification.email_notifier import EmailNotifier
from src.notification.report_builders import (
    build_daily_event_rows,
    build_daily_events_text,
)
from src.notification.report_policy import (
    PRICE_COLORS,
    price_movement,
)


def notice(title, date="2026-11-02", **extra):
    return {
        "title": title,
        "date": date,
        "url": f"https://example.test/{title}",
        **extra,
    }


def test_categories_date_code_order_and_source_priority():
    frame = pd.DataFrame([{"stock_code": "00700", "stock_name": "腾讯控股"}])
    announcements = {
        "00700": [
            notice("翌日披露報表", type="翌日披露報表 - [股份購回]"),
            notice("年度股息"),
            notice("年度報告"),
        ],
        "601088": [
            notice("年度分红实施公告"),
            notice("重大资产重组"),
            notice("季度报告"),
            notice("董事会公告", type="股份回购"),
        ],
        "AAPL": [notice("annual results", type="10-K"), notice("something else")],
    }
    rows = build_daily_event_rows(announcements, {}, frame, as_of="2026-11-02")
    assert [(row["category"], row["market"], row["code"]) for row in rows] == [
        (0, "a_share", "601088"),
        (1, "hk", "00700"),
        (1, "a_share", "601088"),
        (1, "us", "AAPL"),
        (2, "hk", "00700"),
        (2, "a_share", "601088"),
        (3, "a_share", "601088"),
        (4, "hk", "00700"),
        (5, "us", "AAPL"),
    ]
    assert next(row for row in rows if row["code"] == "00700")["name"] == "腾讯控股"


def test_routine_forms_do_not_inherit_high_priority_from_incidental_metadata():
    announcements = {
        "01339": [
            notice("關於召開2026年第三季度業績說明會的公告", type="季度業績"),
            notice("臨時股東會之投票結果", type="股息 / 持續關連交易"),
            notice("2026年10月产销快报"),
        ]
    }
    rows = build_daily_event_rows(announcements, {}, None, as_of="2026-11-02")
    assert [row["category"] for row in rows] == [1, 4, 4]


@pytest.mark.parametrize("code", ["601985", "00700", "508091"])
@pytest.mark.parametrize(
    "title",
    [
        "北京市中伦律师事务所关于差异化分红事项的法律意见书",
        "北京市中倫律師事務所關於差異化分紅事項的法律意見書",
        "分红事项的法律意见书（修订稿）",
        "分紅事項的法律意見書（補充）",
        "北京市某律师事务所关于分红事项的意见书",
        "某律師事務所關於分紅事項的意見書",
        "某律师关于分红事项的意见书",
        "某律師關於分紅事項的意見書",
    ],
)
def test_explicit_legal_forms_override_provider_and_fund_display_categories(
    code, title
):
    item = notice(title, category="分红", type="年度报告 / 股息 / 翌日披露")
    before = deepcopy(item)
    rows = build_daily_event_rows({code: [item]}, {}, None, as_of="2026-11-02")
    assert len(rows) == 1
    assert (
        rows[0]["category"],
        rows[0]["kind"],
        rows[0]["category_label"],
        rows[0]["priority"],
    ) == (5, "其他", "其他", 3)
    assert (rows[0]["title"], rows[0]["url"], rows[0]["date"]) == (
        title,
        item["url"],
        item["date"],
    )
    assert "members" not in rows[0]
    assert item == before


@pytest.mark.parametrize("field", ["category", "type"])
def test_explicit_legal_provider_form_overrides_incidental_dividend_title(field):
    item = notice("关于差异化分红事项", **{field: "法律意見書"})
    rows = build_daily_event_rows({"601985": [item]}, {}, None, as_of="2026-11-02")
    assert [(r["category"], r["kind"]) for r in rows] == [(5, "其他")]


@pytest.mark.parametrize(
    "code,title,extra,expected",
    [
        ("601985", "律师事务所参与分红方案说明", {}, 2),
        ("00700", "律師參與分紅方案說明", {}, 2),
        ("601985", "分红方案的法律风险提示", {}, 2),
        ("601985", "董事会关于分红方案的意见", {}, 2),
        ("601985", "关于分红事项的法律意见", {}, 2),
        ("601985", "保荐机构关于分红事项的核查意见书", {}, 2),
        ("00700", "保薦機構關於分紅事項的意見書", {}, 2),
        ("601985", "律师参与分红方案", {"type": "董事会意见书"}, 2),
        ("601985", "律师参与分红方案；董事会意见书", {}, 2),
    ("601985", "律师参与分红方案，保荐机构关于分红事项的核查意见书", {}, 2),
    ("00700", "律師參與分紅方案，保薦機構關於分紅事項的意見書", {}, 2),
    ("601985", "律师参与分红方案 / 董事会意见书", {}, 2),
    ("601985", "分红方案", {"type": "律师参与 / 保荐机构意见书"}, 2),
        ("601985", "Legal opinion on dividend distribution", {}, 2),
        ("601985", "分红实施公告", {"url": "https://example.test/法律意见书"}, 2),
        ("601985", "分红事项", {"type": "年度报告"}, 1),
        ("00700", "年度股息", {"type": "翌日披露"}, 4),
        ("508091", "华夏基础设施证券投资基金2025年年度审计报告", {}, 1),
    ],
)
def test_legal_noise_rule_keeps_nonlegal_forms_and_other_source_priorities(
    code, title, extra, expected
):
    item = notice(title, **extra)
    rows = build_daily_event_rows({code: [item]}, {}, None, as_of="2026-11-02")
    assert len(rows) == 1
    assert (rows[0]["category"], rows[0]["title"], rows[0]["priority"]) == (
        expected,
        title,
        3,
    )


def test_calendar_cutoff_timezone_missing_date_and_pending_items_are_non_mutating():
    announcements = {
        "601088": [
            notice("旧年报", "2024-02-28"),
            notice("边界年报", "2024-02-29"),
            notice("年度分红", "2024-02-28", published_at="2024-02-28T16:30:00Z"),
            notice("无法确认日期", "invalid"),
            notice("2023年年度报告", "2024-03-29"),
        ]
    }
    original = deepcopy(announcements)
    placements = {"601088": {"unlock_date": "2028-01-10", "issue_price": 8.3}}
    pending = [
        {
            "code": "601088",
            "status": "已除权未派息",
            "ex_date": "2023-01-01",
            "payment_date": "2024-04-01",
        }
    ]
    config = {"report": {"events": {"announcement_lookback_months": 1}}}
    rows = build_daily_event_rows(
        announcements,
        placements,
        None,
        pending,
        as_of="2024-03-31T19:00:00+08:00",
        config=config,
    )
    titles = "|".join(row["title"] for row in rows)
    assert "旧年报" not in titles and "边界年报" in titles
    assert "年度分红" in titles and "2023年年度报告" in titles
    assert "2028-01-10" in titles and "2023-01-01" in titles
    assert next(row for row in rows if row["title"] == "无法确认日期")["date"] == ""
    assert announcements == original
    longer = {"report": {"events": {"announcement_lookback_months": 2}}}
    assert any(
        row["title"] == "旧年报"
        for row in build_daily_event_rows(
            announcements, {}, None, as_of="2024-03-31", config=longer
        )
    )


def test_routine_merge_preserves_every_link_across_email_and_bot(tmp_path):
    notices = [
        notice(
            "翌日披露報表", date=f"2026-11-0{day}", url=f"https://example.test/{day}"
        )
        for day in (1, 2)
    ]
    notices += [notice("证券变动月报表"), notice("股东会通函"), notice("董事会通函")]
    announcements = {"09999": notices}
    frame = pd.DataFrame([{"stock_code": "09999", "stock_name": "网易"}])
    config = {"email": {"archive_dir": str(tmp_path)}}
    rows = build_daily_event_rows(announcements, {}, frame, as_of="2026-11-02")
    assert len(rows) == 4
    merged = next(row for row in rows if len(row.get("members", [])) == 2)
    assert [member["date"] for member in merged["members"]] == [
        "2026-11-02",
        "2026-11-01",
    ]
    html = EmailNotifier(config)._build_daily_events_section(
        announcements, {}, frame, report_as_of="2026-11-02"
    )
    soup = BeautifulSoup(html, "html.parser")
    assert len(soup.select(".event-routine")) == 1 and "2份" in soup.get_text()
    assert soup.select(".event-instrument, .event-market") == []
    assert len(soup.select(".event-row")) == 6  # Summary plus five actual members.
    assert all(
        "港股 · 09999 · 网易 · " in row.get_text() for row in soup.select(".event-row")
    )
    assert soup.select_one(".section-count").get_text() == "5份事项"
    assert {link["href"] for link in soup.select("a")} == {
        item["url"] for item in notices
    }
    session = SimpleNamespace(
        config=config,
        announcements=announcements,
        placements={},
        created_at="2026-11-02",
    )
    text = build_daily_events_text(session, frame)
    assert text.splitlines()[0] == "例行披露"
    assert "例行披露 · 港股" not in text
    assert text.count("港股 · 09999 · 网易 · ") == 6
    assert all(item["url"] in text for item in notices)


def test_routine_anchor_uses_latest_member_across_markets_and_keeps_unknowns():
    announcements = {
        "00700": [
            notice("翌日披露股份购回", date=day, url=f"https://example.test/hk/{i}")
            for i, day in enumerate(("2026-11-01", "", "2026-12-01"))
        ],
        "601088": [notice("业绩说明会", date="2026-12-02")],
        "09999": [notice("翌日披露股份购回", date="2026-11-25")],
    }
    rows = build_daily_event_rows(announcements, {}, None, as_of="2026-12-02")
    assert [(r["code"], r["date"]) for r in rows] == [
        ("601088", "2026-12-02"),
        ("00700", "2026-12-01"),
        ("09999", "2026-11-25"),
    ]
    assert [m["date"] for m in rows[1]["members"]] == ["2026-12-01", "2026-11-01", ""]
    assert {m["url"] for m in rows[1]["members"]} == {
        a["url"] for a in announcements["00700"]
    }
    assert "members" not in rows[0]
    assert sum(len(r.get("members") or [r]) for r in rows) == 5


def test_same_day_ties_use_code_title_url_and_missing_name_falls_back_to_code():
    announcements = {
        "601088": [
            notice("分红B", url="https://example.test/b"),
            notice("分红A", url="https://example.test/z"),
            notice("分红A", url="https://example.test/a"),
        ],
        "00700": [notice("分红Z")],
        "G3B.SI": [notice("Distribution", date="2026-11-03")],
    }
    frame = pd.DataFrame(
        [
            {"stock_code": "601088", "stock_name": float("nan")},
            {"stock_code": "00700", "stock_name": "  "},
        ]
    )
    rows = build_daily_event_rows(announcements, {}, frame, as_of="2026-11-03")
    assert [(r["code"], r["title"], r["url"]) for r in rows] == [
        ("G3B.SI", "Distribution", "https://example.test/Distribution"),
        ("00700", "分红Z", "https://example.test/分红Z"),
        ("601088", "分红A", "https://example.test/a"),
        ("601088", "分红A", "https://example.test/z"),
        ("601088", "分红B", "https://example.test/b"),
    ]
    assert all(r["name"] == r["code"] for r in rows)


@pytest.mark.parametrize(
    "close,previous,direction,change",
    [
        (10.2, 10, "up", "+2.00%"),
        (9.8, 10, "down", "-2.00%"),
        (10, 10, "flat", "+0.00%"),
        (10.00001, 10, "up", "+0.00%"),
        (10, None, "unknown", "涨跌未知"),
        (10, 0, "unknown", "涨跌未知"),
        (float("nan"), 10, "unknown", "涨跌未知"),
    ],
)
def test_unrounded_movement_is_used_in_real_daily_cells(
    tmp_path, close, previous, direction, change
):
    assert price_movement(close, previous) == (direction, change)
    notifier = EmailNotifier({"email": {"archive_dir": str(tmp_path)}})
    row = {
        "group": "a_share",
        "code": "601088",
        "name": "中国神华",
        "roe": 0,
        "entry": {"open": 10, "close": close, "prev_close": previous},
    }
    soup = BeautifulSoup(notifier._build_daily_watchlist_section([row]), "html.parser")
    cell = soup.select_one(".current-quote")
    assert PRICE_COLORS[direction] in cell["style"] and cell.strong is not None
    assert cell.select_one(".price-change").get_text() == change
