"""Fund event presentation contracts, with frozen non-fund classification cases."""

from copy import deepcopy
from inspect import signature
from itertools import permutations

import pandas as pd
import pytest

from src.notification.report_builders import (
    build_daily_event_rows,
    daily_event_display_rows,
    group_daily_event_rows,
)

AS_OF = "2026-11-04"
ROW_KEYS = {
    "date",
    "code",
    "kind",
    "title",
    "url",
    "source_links",
    "category",
    "priority",
    "category_label",
    "market",
    "market_label",
    "name",
}


def announcement(
    title, *, day="2026-11-03", url="https://example.test/notice.pdf", **extra
):
    return {"title": title, "date": day, "url": url, **extra}


def pending(**extra):
    return {
        "code": "520550",
        "status": "未除权",
        "ex_date": "2026-11-05",
        "payment_date": "2026-11-07",
        "cash_per_share": 0.12,
        "currency": "CNY",
        "source": "fund_distribution",
        **extra,
    }


FUND_CASES = [
    ("基金收益分配公告", "收益分配", 2, "分红派息"),
    ("基金第十次分红公告", "其他", 2, "分红派息"),
    ("基金2026年第三季度报告", "季报", 1, "财报业绩"),
    ("基金2025年年度报告", "年报", 1, "财报业绩"),
    ("基金2026年中期报告", "半年报", 1, "财报业绩"),
    ("基础设施证券投资基金2025年年度审计报告", "年度报告", 1, "财报业绩"),
    ("基金份额折算结果及恢复交易和申购赎回公告", "其他", 3, "股权融资与解禁"),
    (
        "实施基金份额拆分并调整最小申购、赎回单位的公告",
        "基金折算/拆分",
        3,
        "股权融资与解禁",
    ),
    ("基金份额合并公告", "其他", 3, "股权融资与解禁"),
    ("基金扩募公告", "其他", 3, "股权融资与解禁"),
    ("基金新增份额上市公告", "其他", 3, "股权融资与解禁"),
    ("基金份额解除限售的公告", "限售解禁解锁", 3, "股权融资与解禁"),
    ("基金关联交易公告", "其他", 0, "重组并购与重大事项"),
    ("基金持有人大会会议通知", "持有人大会", 4, "例行披露"),
    ("基金持有人大会投票表决结果", "持有人大会", 4, "例行披露"),
    ("基金持有人大会关于收益分配议案的公告", "持有人大会", 4, "例行披露"),
]


@pytest.mark.parametrize("code,exchange", [("508091", "sse"), ("180101", "cninfo")])
@pytest.mark.parametrize("title,subtype,category,label", FUND_CASES)
def test_fund_kind_mapping_uses_group_identity_without_mutating_input(
    code, exchange, title, subtype, category, label
):
    # Legacy rows can lack stock_code; the enclosing group already identifies it.
    item = announcement(title, type=subtype, exchange=exchange)
    before = deepcopy(item)
    rows = build_daily_event_rows({code: [item]}, {}, None, as_of=AS_OF)
    assert len(rows) == 1
    assert rows[0] == {
        "date": "2026-11-03",
        "code": code,
        "kind": label,
        "title": title,
        "url": item["url"],
        "source_links": [{"url": item["url"], "ref": ""}],
        "category": category,
        "priority": 3,
        "category_label": label,
        "market": "a_share",
        "market_label": "A股",
        "name": code,
    }
    assert item == before
    assert set(rows[0]) == ROW_KEYS


# Frozen from the unmodified report builder before round 2. In particular,
# "解除限售" is OTHER here while "限售解禁" is financing; do not improve the
# equity/overseas keyword rules as a side effect of the mainland fund mapping.
NON_FUND_CASES = [
    ("基金份额合并公告", 0, "重组并购与重大事项"),
    ("解除限售公告", 5, "其他"),
    ("限售解禁公告", 3, "股权融资与解禁"),
    ("收益分配公告", 5, "其他"),
    ("基金年度审计报告", 5, "其他"),
    ("基金持有人大会公告", 5, "其他"),
    ("基金持有人大会投票表决结果", 4, "投票结果"),
    ("季度报告", 1, "财报业绩"),
    ("分红公告", 2, "分红派息"),
    ("翌日披露股份购回", 4, "翌日披露"),
    ("证券变动月报表", 4, "证券变动月报表"),
    ("业绩说明会", 4, "业绩说明会"),
    ("关联交易公告", 0, "重组并购与重大事项"),
    ("基金份额拆分公告", 5, "其他"),
    ("扩募公告", 5, "其他"),
    ("新增份额上市公告", 5, "其他"),
]


@pytest.mark.parametrize(
    "code,exchange,market",
    [
        ("601088", "sse", "a_share"),
        ("00700", "hkex", "hk"),
        ("VOO", "sec", "us"),
        ("C38U.SI", "sgx", "sg"),
    ],
)
@pytest.mark.parametrize("title,category,kind", NON_FUND_CASES)
def test_non_fund_classification_remains_exactly_the_baseline(
    code, exchange, market, title, category, kind
):
    item = announcement(title, exchange=exchange, stock_code=code)
    rows = build_daily_event_rows({code: [item]}, {}, None, as_of=AS_OF)
    assert len(rows) == 1
    row = rows[0]
    assert (row["category"], row["kind"], row["market"], row["priority"]) == (
        category,
        kind,
        market,
        3,
    )
    assert row["title"] == title and row["url"] == item["url"]
    if kind in {"翌日披露", "证券变动月报表"}:
        assert len(row["members"]) == 1
    else:
        assert set(row) == ROW_KEYS


@pytest.mark.parametrize(
    "code,exchange,title,subtype,category,kind",
    [
        ("601088", "sse", "关于合并的公告", "年度报告", 1, "财报业绩"),
        ("00700", "hkex", "年度分紅", "翌日披露", 4, "翌日披露"),
        ("VOO", "sec", "基金股东报告", "N-CSRS/A", 1, "财报业绩"),
        ("BRK.B", "sec", "Report", "10-K", 1, "财报业绩"),
        ("C38U.SI", "sgx", "Announcement", "Distribution", 2, "分红派息"),
    ],
)
def test_non_fund_provider_classification_precedence_is_preserved(
    code, exchange, title, subtype, category, kind
):
    rows = build_daily_event_rows(
        {code: [announcement(title, exchange=exchange, type=subtype)]},
        {},
        None,
        as_of=AS_OF,
    )
    assert (rows[0]["category"], rows[0]["kind"]) == (category, kind)


def test_pending_and_official_duplicates_are_separate_with_no_cross_group_merge():
    official = announcement("基金收益分配公告", day="2026-11-03")
    event = pending(source_url=official["url"])
    rows = build_daily_event_rows(
        {"520550": [official, deepcopy(official)]},
        {},
        None,
        [event, deepcopy(event)],
        as_of=AS_OF,
    )
    assert len(rows) == 2
    assert [(row["kind"], row["priority"], row["date"]) for row in rows] == [
        ("未除权", 1, "2026-11-05"),
        ("分红派息", 3, "2026-11-03"),
    ]
    assert rows[0]["url"] == rows[1]["url"] == official["url"]
    assert [group["category"] for group in group_daily_event_rows(rows)] == [
        "未除权",
        "分红派息",
    ]
    assert all(set(row) == ROW_KEYS for row in rows)


@pytest.mark.parametrize(
    "change",
    [
        {"ex_date": "2026-11-06"},
        {"payment_date": "2026-11-08"},
        {"cash_per_share": 0.12001},
        {"currency": "USD"},
        {"source": "stored_corporate_action"},
        {"source_url": "https://example.test/other"},
        {"event_id": "another-explicit-event"},
    ],
)
def test_distinct_pending_records_are_not_inferred_to_be_the_same_event(change):
    first = pending()
    second = {**first, **change}
    rows = build_daily_event_rows({}, {}, None, [first, second], as_of=AS_OF)
    assert len(rows) == 2
    assert all(row["kind"] == "未除权" for row in rows)


def test_nearby_dividends_and_distinct_documents_remain_individual():
    items = [
        announcement("基金第十次收益分配公告", url="https://example.test/10.pdf"),
        announcement("基金第十次收益分配公告更正", url="https://example.test/10a.pdf"),
        announcement(
            "基金第十一次收益分配公告",
            day="2026-11-02",
            url="https://example.test/11.pdf",
        ),
    ]
    rows = build_daily_event_rows(
        {"520550": items},
        {},
        None,
        [pending(), pending(ex_date="2026-11-06", payment_date="2026-11-08")],
        as_of=AS_OF,
    )
    assert len(rows) == 5
    assert len([row for row in rows if row["kind"] == "未除权"]) == 2
    notices = [row for row in rows if row["kind"] == "分红派息"]
    assert {row["url"] for row in notices} == {item["url"] for item in items}
    assert all("members" not in row for row in rows)


def test_paid_schedule_disappears_but_official_publication_survives():
    item = announcement("基金收益分配公告", day="2026-11-01")
    before = build_daily_event_rows(
        {"520550": [item]},
        {},
        None,
        [pending()],
        as_of=AS_OF,
    )
    after = build_daily_event_rows({"520550": [item]}, {}, None, [], as_of="2026-11-08")
    assert len(after) == 1
    assert after[0] == before[1]
    assert after[0]["date"] == "2026-11-01"


def test_fund_notices_keep_display_cutoff_and_pending_schedule_exemption():
    items = [
        announcement(
            "基金收益分配公告", day="2026-09-30", url="https://example.test/old"
        ),
        announcement(
            "基金收益分配公告", day="2026-10-01", url="https://example.test/boundary"
        ),
    ]
    rows = build_daily_event_rows(
        {"520550": items},
        {},
        None,
        [
            pending(
                status="已除权未派息", ex_date="2026-09-30", payment_date="2026-12-02"
            )
        ],
        as_of="2026-12-01",
    )
    assert [(row["date"], row["kind"]) for row in rows] == [
        ("2026-09-30", "已除权未派息"),
        ("2026-10-01", "分红派息"),
    ]


def test_meetings_remain_individual_while_legacy_routine_disclosures_merge():
    meetings = [
        announcement(
            "基金持有人大会会议通知",
            day="2026-11-01",
            url="https://example.test/meeting",
        ),
        announcement(
            "基金持有人大会通知更正公告",
            day="2026-11-02",
            url="https://example.test/change",
        ),
        announcement("基金持有人大会投票表决结果", url="https://example.test/result"),
    ]
    routine = [
        announcement(title, url=f"https://example.test/routine/{kind}/{i}")
        for kind, title in enumerate(("翌日披露股份购回", "证券变动月报表"))
        for i in range(2)
    ]
    rows = build_daily_event_rows(
        {"508091": meetings, "00700": routine}, {}, None, as_of=AS_OF
    )
    assert len(rows) == 5
    fund_rows = [row for row in rows if row["code"] == "508091"]
    assert [row["date"] for row in fund_rows] == [
        "2026-11-03",
        "2026-11-02",
        "2026-11-01",
    ]
    assert {row["url"] for row in fund_rows} == {item["url"] for item in meetings}
    assert all(row["kind"] == "例行披露" and "members" not in row for row in fund_rows)
    assert [
        (row["kind"], len(row["members"])) for row in rows if row["code"] == "00700"
    ] == [("翌日披露", 2), ("证券变动月报表", 2)]


def test_date_sort_order_has_no_extra_fund_or_market_priority():
    notices = {
        "601088": [announcement("合并公告")],
        "00700": [announcement("合併公告")],
        "VOO": [announcement("基金股东报告", type="N-CSRS")],
        "C38U.SI": [announcement("Financial statements")],
        "508091": [
            announcement(
                "基金年度审计报告", day="2026-11-01", url="https://example.test/audit"
            ),
            announcement(
                "基金年度报告", day="2026-11-03", url="https://example.test/annual"
            ),
            announcement("基金年度报告", day="", url="https://example.test/undated"),
            announcement("基金份额合并公告", url="https://example.test/units"),
        ],
        "520550": [announcement("基金收益分配公告")],
    }
    rows = build_daily_event_rows(
        notices,
        {"601088": {"unlock_date": "2027-01-01"}},
        None,
        [pending(), pending(status="已除权未派息", ex_date="2026-08-01")],
        as_of=AS_OF,
    )
    assert [(r["priority"], r["category"], r["code"], r["date"]) for r in rows] == [
        (0, 2, "520550", "2026-08-01"),
        (1, 2, "520550", "2026-11-05"),
        (2, 3, "601088", "2027-01-01"),
        (3, 0, "00700", "2026-11-03"),
        (3, 0, "601088", "2026-11-03"),
        (3, 1, "508091", "2026-11-03"),
        (3, 1, "C38U.SI", "2026-11-03"),
        (3, 1, "VOO", "2026-11-03"),
        (3, 1, "508091", "2026-11-01"),
        (3, 1, "508091", ""),
        (3, 2, "520550", "2026-11-03"),
        (3, 3, "508091", "2026-11-03"),
    ]


def test_builder_signature_and_non_fund_pending_behavior_are_unchanged():
    assert str(signature(build_daily_event_rows)) == (
        "(announcements, placements, stock_data, dividend_events=None, *, as_of=None, config=None)"
    )
    item = pending(code="601088")
    rows = build_daily_event_rows({}, {}, None, [item, deepcopy(item)], as_of=AS_OF)
    assert len(rows) == 2  # Round 2 does not change non-fund pending presentation.
    assert all(set(row) == ROW_KEYS for row in rows)


@pytest.mark.parametrize("codes", list(permutations(["510300", "159209", "508091"])))
def test_same_document_merges_all_fund_identities_in_stable_order(codes):
    item = announcement("旗下基金关联交易公告", url="https://example.test/a?x=1&y=2")
    notices = {c: [deepcopy(item), deepcopy(item)] for c in codes}
    # HTML escaping alone does not establish a different document.
    notices["508091"][0]["url"] = "https://example.test/a?x=1&amp;y=2"
    notices["508091"][1] = deepcopy(notices["508091"][0])
    before = deepcopy(notices)
    rows = build_daily_event_rows(
        notices,
        {},
        pd.DataFrame(
            [
                {"stock_code": "159209", "stock_name": "甲基金"},
                {"stock_code": "508091", "stock_name": "乙REIT"},
            ]
        ),
        as_of=AS_OF,
    )
    assert rows == [
        {
            "date": "2026-11-03",
            "code": "159209",
            "name": "甲基金",
            "kind": "重组并购与重大事项",
            "category": 0,
            "category_label": "重组并购与重大事项",
            "priority": 3,
            "market": "a_share",
            "market_label": "A股",
            "title": item["title"],
            "url": item["url"],
            "source_links": [{"url": item["url"], "ref": ""}],
            "codes": ["159209", "508091", "510300"],
            "names": {"159209": "甲基金", "508091": "乙REIT", "510300": "510300"},
        }
    ]
    assert set(rows[0]) == ROW_KEYS | {"codes", "names"}
    assert daily_event_display_rows(rows[0]) == [
        {
            "date": "2026-11-03",
            "detail": "A股 · 159209/508091/510300 · 甲基金/乙REIT/510300 · 旗下基金关联交易公告",
            "source_links": [{"url": item["url"], "ref": ""}],
        }
    ]
    assert notices == before


@pytest.mark.parametrize(
    "change",
    [
        {"title": "旗下基金关联交易公告更正"},
        {"title": "旗下基金关联交易公告 "},
        {"date": "2026-11-02"},
        {"date": "not-a-date"},
        {"url": "https://example.test/other"},
        {"url": "https://example.test/notice.pdf?version=2"},
        {"url": "https://example.test/notice.pdf#appendix"},
    ],
)
def test_cross_fund_key_requires_exact_title_full_url_and_valid_date(change):
    first = announcement("旗下基金关联交易公告")
    second = {**first, **change}
    rows = build_daily_event_rows(
        {"510300": [first], "510500": [second]}, {}, None, as_of=AS_OF
    )
    assert len(rows) == 2
    assert all(set(row) == ROW_KEYS for row in rows)
    assert {row["code"] for row in rows} == {"510300", "510500"}
    assert {(r["title"], r["url"], r["date"]) for r in rows} == {
        (first["title"], first["url"], first["date"]),
        (
            second["title"],
            second["url"],
            "" if change.get("date") == "not-a-date" else second["date"],
        ),
    }


@pytest.mark.parametrize(
    "change", [{"url": ""}, {"url": None}, {"date": ""}, {"date": "invalid"}]
)
def test_identical_missing_document_evidence_cannot_merge(change):
    item = {**announcement("旗下基金关联交易公告"), **change}
    rows = build_daily_event_rows(
        {"510300": [item], "510500": [deepcopy(item)]}, {}, None, as_of=AS_OF
    )
    assert [r["code"] for r in rows] == ["510300", "510500"]
    assert all(set(row) == ROW_KEYS for row in rows)


def test_cross_fund_merge_excludes_equities_overseas_pending_and_placements():
    item = announcement("旗下基金关联交易公告")
    codes = ["510500", "510300", "601088", "02800", "VOO", "C38U.SI"]
    rows = build_daily_event_rows(
        {c: [deepcopy(item)] for c in codes},
        {c: {"unlock_date": "2026-11-07"} for c in codes[:2]},
        None,
        [pending(code=c, source_url=item["url"]) for c in codes[:2]],
        as_of=AS_OF,
    )
    assert [(r["priority"], r["code"]) for r in rows] == [
        (1, "510300"),
        (1, "510500"),
        (2, "510300"),
        (2, "510500"),
        (3, "02800"),
        (3, "510300"),
        (3, "601088"),
        (3, "C38U.SI"),
        (3, "VOO"),
    ]
    assert [r["codes"] for r in rows if "codes" in r] == [["510300", "510500"]]
    assert sum(len(r.get("members") or [r]) for r in rows) == 9


def test_single_fund_dedup_rule_is_unchanged_by_document_merging():
    first = announcement("基金关联交易公告")
    second_title = {**first, "title": "基金关联交易公告修订标题"}
    other_url = {**first, "url": first["url"] + "?v=2"}
    other_date = {**first, "date": "2026-11-02"}
    rows = build_daily_event_rows(
        {"510300": [first, deepcopy(first), second_title, other_url, other_date]},
        {},
        None,
        as_of=AS_OF,
    )
    # Existing same-fund identity is (code, date, URL or title), not the new
    # cross-fund triple. Preserve that rule rather than introducing a new one.
    assert [(r["date"], r["url"], r["title"]) for r in rows] == [
        (first["date"], first["url"], first["title"]),
        (other_url["date"], other_url["url"], other_url["title"]),
        (other_date["date"], other_date["url"], other_date["title"]),
    ]
    assert all(set(row) == ROW_KEYS for row in rows)
