"""Offline contract tests; synthetic responses are not live acquisition evidence."""

import json
import socket
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from zoneinfo import ZoneInfo

from src.data import announcement_fetcher
from src.data.announcement_fetcher import AnnouncementFetcher
from src.data.fund_announcements import classify_fund_notice, is_fund_report

NOW = datetime(2026, 12, 1, 12, tzinfo=ZoneInfo("Asia/Shanghai"))


@pytest.fixture(autouse=True)
def offline_clock(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("policy tests must not access the network")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr(announcement_fetcher, "datetime", clock)


def notice(title, *, code="508091", age=0, subtype="其他", category="基金运作"):
    return {
        "stock_code": code,
        "exchange": "sse" if code.startswith("5") else "cninfo",
        "title": title,
        "date": (NOW.date() - timedelta(days=age)).isoformat(),
        "url": f"https://example.test/{code}/{age}/{title}.pdf",
        "type": subtype,
        "category": category,
    }


ALLOWED = [
    ("基金2026年年度报告", "periodic_report"),
    ("基金2026年中期报告", "periodic_report"),
    ("基金2026年半年度报告", "periodic_report"),
    ("基金2026年第三季度报告", "periodic_report"),
    ("基金2026年第一次分红公告", "distribution"),
    ("基金收益分配公告", "distribution"),
    ("基金权益分派公告", "distribution"),
    ("基金份额折算结果公告", "unit_change"),
    ("基金份额拆分公告", "unit_change"),
    ("基金份额合并公告", "unit_change"),
    ("基金扩募公告", "offering"),
    ("基金新增份额上市公告", "offering"),
    ("基金解除限售提示性公告", "unlock"),
    ("基金限售份额上市流通公告", "unlock"),
    ("基金关联交易公告", "related_transaction"),
    ("基金份额持有人大会召开公告", "holder_meeting"),
    ("基金持有人大会表决结果公告", "holder_meeting"),
    ("基础设施基金2025年度审计报告", "annual_audit"),
]


@pytest.mark.parametrize("title,kind", ALLOWED)
def test_each_approved_class_reaches_public_collection(title, kind, monkeypatch):
    row = notice(title)
    assert classify_fund_notice(row).kind == kind
    fetcher = AnnouncementFetcher({})
    read = Mock(return_value=[row])
    monkeypatch.setattr(fetcher, "_fetch_fund_disclosures", read)
    assert fetcher.get_recent_important_announcements(["508091"], 7, 420) == {
        "508091": [row]
    }
    assert "reports_only" not in read.call_args.kwargs
    assert fetcher.announcement_diagnostics["508091"]["important_count"] == 1


@pytest.mark.parametrize("change", ["更正", "补充", "延期", "取消"])
@pytest.mark.parametrize("title,kind", ALLOWED)
def test_identifiable_amendments_keep_their_subject(change, title, kind):
    for subtype in ("其他", f"{change}公告"):
        row = notice(f"关于{title}的{change}公告", subtype=subtype)
        assert classify_fund_notice(row).kind == kind
        unknown = notice(f"关于事项的{change}公告", subtype=subtype)
        assert classify_fund_notice(unknown).kind is None


EXCLUDED = [
    "基金招募说明书更新（涉及收益分配）",
    "基金产品资料概要更新（涉及分红）",
    "基金合同收益分配条款更新",
    "基金托管协议更新（涉及收益分配）",
    "新增销售机构及收益分配业务公告",
    "基金费率调整及分红说明",
    "基金销售服务费调整",
    "基金申购赎回安排",
    "基金申购、赎回清单",
    "基金暂停大额申购公告",
    "基金恢复赎回公告",
    "基金净值披露公告",
    "基金份额净值公告",
    "基金做市商变更公告",
    "基金2025年年度评估报告",
    "基金2025年年度报告摘要",
    "基金2026年中期报告提示性公告",
    "基金2026年季度报告披露公告",
]


@pytest.mark.parametrize("title", EXCLUDED)
def test_exclusions_override_matching_subtype_and_never_fallback(title, monkeypatch):
    row = notice(title, subtype="分红公告")
    assert classify_fund_notice(row).reason == "excluded"
    fetcher = AnnouncementFetcher({})
    monkeypatch.setattr(fetcher, "_fetch_fund_disclosures", lambda *a: [row])
    assert fetcher.get_recent_important_announcements(["508091"]) == {"508091": []}
    diagnostic = fetcher.announcement_diagnostics["508091"]
    assert diagnostic["rejection_counts"] == {"excluded": 1}
    assert diagnostic["truncated_count"] == 0


def test_source_title_precedence_and_unknown_codes():
    assert (
        classify_fund_notice(notice("公告", subtype="收益分配")).kind == "distribution"
    )
    assert (
        classify_fund_notice(notice("基金收益分配公告", subtype="")).kind
        == "distribution"
    )
    assert classify_fund_notice(notice("公告", category="分红公告")).kind is None
    assert classify_fund_notice(notice("公告", category="临时报告")).kind is None
    assert classify_fund_notice(notice("公告", category="定期报告")).kind is None
    fallback = classify_fund_notice(
        notice("基金收益分配公告", subtype="未支持的具体业务")
    )
    assert fallback.kind == "distribution"
    assert fallback.reason == "accepted_title_unmapped_subtype"
    assert fallback.unmapped_subtype == "未支持的具体业务"
    assert (
        classify_fund_notice(
            notice("基金收益分配公告", code="159655", subtype="010901")
        ).kind
        == "distribution"
    )


# Exact title/type/category/date excerpts from the user's official SSE directory
# capture, .tmp/fund_mail_20261103/{508091,510500}.json (2026-11-03).
# SHA256: 508091 = 99663e9966fdebc9be33aba8d1a4ed83121002405460b3f0a4341e42ed561159
# SHA256: 510500 = b4e7efa41fbf2f2583927da34ad695635c05e586c10284b42ebef4a13c224042
# Embedded excerpts make the regression portable; tests do not require .tmp or
# pretend these historical publications are eligible for today's report window.
OFFICIAL_SSE_CASES = [
    (
        "508091",
        "2026-03-27",
        "华夏凯德商业资产封闭式基础设施证券投资基金2025年年度审计报告",
        "年度报告",
        "定期报告(REITS)",
        "annual_audit",
        "accepted",
    ),
    (
        "508091",
        "2026-09-18",
        "华夏基金管理有限公司关于华夏凯德消费封闭式基础设施证券投资基金基金份额解除限售的公告",
        "限售解禁解锁",
        "基金运作(REITS)",
        "unlock",
        "accepted_title_unmapped_subtype",
    ),
    (
        "510500",
        "2021-10-27",
        "中证500交易型开放式指数证券投资基金2021年第3季度报告",
        "季报",
        "定期报告(基金)",
        "periodic_report",
        "accepted",
    ),
    (
        "510500",
        "2021-08-31",
        "中证500交易型开放式指数证券投资基金2021年中期报告",
        "半年报",
        "定期报告(基金)",
        "periodic_report",
        "accepted",
    ),
    (
        "510500",
        "2021-03-31",
        "中证500交易型开放式指数证券投资基金2020年年度报告",
        "年报",
        "定期报告(基金)",
        "periodic_report",
        "accepted",
    ),
    (
        "510500",
        "2013-10-24",
        "500ETF第三季度季报",
        "季报",
        "定期报告(基金)",
        "periodic_report",
        "accepted",
    ),
    (
        "510500",
        "2022-08-23",
        "关于中证500交易型开放式指数证券投资基金实施基金份额拆分并调整最小申购、赎回单位及相关业务安排的公告",
        "基金折算/拆分",
        "基金运作(基金)",
        "unit_change",
        "accepted",
    ),
    (
        "510500",
        "2015-04-15",
        "关于中证500交易型开放式指数证券投资基金份额折算结果及恢复交易和申购赎回公告",
        "其他",
        "临时报告(基金)",
        "unit_change",
        "accepted",
    ),
    (
        "510500",
        "2015-04-03",
        "关于中证500交易型开放式指数证券投资基金实施基金份额折算及相关业务安排的公告",
        "其他",
        "临时报告(基金)",
        "unit_change",
        "accepted",
    ),
    (
        "510500",
        "2015-04-03",
        "中证500交易型开放式指数证券投资基金因份额折算暂停申购赎回业务的公告",
        "其他",
        "临时报告(基金)",
        None,
        "excluded",
    ),
    (
        "510500",
        "2015-08-12",
        "南方基金管理有限公司关于修订公司旗下开放式指数基金基金合同有关基金关联交易限制等投资限制条款的公告",
        "其他",
        "临时报告(基金)",
        None,
        "excluded",
    ),
    (
        "508091",
        "2026-03-27",
        "华夏凯德商业资产封闭式基础设施证券投资基金2025年年度评估报告",
        "年度报告",
        "定期报告(REITS)",
        None,
        "excluded",
    ),
]


@pytest.mark.parametrize(
    "code,day,title,subtype,category,kind,reason", OFFICIAL_SSE_CASES
)
def test_official_directory_subject_and_provider_label_regressions(
    code, day, title, subtype, category, kind, reason
):
    row = notice(title, code=code, subtype=subtype, category=category)
    row["date"] = day
    decision = classify_fund_notice(row)
    assert decision.kind == kind
    assert decision.reason == reason
    assert decision.unmapped_subtype == (
        subtype if reason == "accepted_title_unmapped_subtype" else None
    )


def test_unmapped_title_evidence_reaches_diagnostics_and_resets(monkeypatch):
    rows = [
        notice("基金收益分配公告", subtype="未支持的具体业务"),
        notice("基金份额解除限售公告", subtype="限售解禁解锁"),
        notice("基金季度报告", subtype="未映射报告标签"),
        notice("基金招募说明书中的收益分配", subtype="未知产品标签"),
        notice("其他事项公告", subtype="未知事项标签"),
    ]
    fetcher = AnnouncementFetcher({})
    read = Mock(side_effect=[rows, ValueError("source unavailable"), []])
    monkeypatch.setattr(fetcher, "_fetch_fund_disclosures", read)
    assert fetcher.get_recent_important_announcements(["508091"])["508091"] == rows[:3]
    diagnostic = fetcher.announcement_diagnostics["508091"]
    assert diagnostic["title_fallback_count"] == 3
    assert diagnostic["title_fallbacks"] == [
        {
            "title": row["title"],
            "url": row["url"],
            "date": row["date"],
            "type": row["type"],
            "category": row["category"],
            "kind": kind,
            "reason": "accepted_title_unmapped_subtype",
        }
        for row, kind in zip(rows[:3], ("distribution", "unlock", "periodic_report"))
    ]
    assert diagnostic["rejection_counts"] == {"excluded": 1, "not_whitelisted": 1}
    assert diagnostic["source_count"] == 5
    assert diagnostic["eligible_count"] == diagnostic["returned_count"] == 3
    assert diagnostic["truncated_count"] == 0
    assert fetcher.fetch_announcements(["508091"]) == {"508091": []}
    assert fetcher.announcement_diagnostics["508091"]["title_fallbacks"] == []
    assert fetcher.announcement_diagnostics["508091"]["title_fallback_count"] is None
    assert fetcher.fetch_announcements(["508091"]) == {"508091": []}
    assert fetcher.announcement_diagnostics["508091"]["title_fallbacks"] == []
    assert fetcher.announcement_diagnostics["508091"]["title_fallback_count"] == 0
    assert diagnostic["title_fallback_count"] == 3  # Prior snapshot is unchanged.


@pytest.mark.parametrize("action", ["折算", "拆分", "合并"])
def test_unit_action_subject_can_include_trading_arrangements(action):
    assert (
        classify_fund_notice(notice(f"基金份额{action}及调整申购赎回安排的公告")).kind
        == "unit_change"
    )
    assert (
        classify_fund_notice(notice(f"基金因份额{action}暂停申购赎回业务的公告")).reason
        == "excluded"
    )
    assert (
        classify_fund_notice(notice(f"基金份额{action}方案及基金合同更新的公告")).reason
        == "excluded"
    )


@pytest.mark.parametrize(
    "title",
    [
        "基金因份额折算及系统维护暂停申购赎回业务的公告",
        "基金因份额拆分方案实施暂停申购赎回业务的公告",
    ],
)
def test_unit_change_in_causal_clause_is_still_trading_notice(title):
    decision = classify_fund_notice(notice(title))
    assert decision.kind is None
    assert decision.reason == "excluded"


@pytest.mark.parametrize("report", ["年报", "半年报", "季报"])
@pytest.mark.parametrize("suffix", ["摘要", "提示性公告", "披露公告"])
def test_short_report_names_do_not_weaken_document_exclusions(report, suffix):
    assert (
        classify_fund_notice(notice(f"基金2025年{report}{suffix}")).reason == "excluded"
    )


def test_report_family_does_not_bypass_reit_audit_subject_or_other_conflicts():
    decision = classify_fund_notice(
        notice("基金年度审计报告", code="510500", subtype="年度报告")
    )
    assert decision.kind is None and decision.reason == "not_reit_audit"
    for title in ("基金年度审计报告", "基金季度报告"):
        decision = classify_fund_notice(notice(title, subtype="收益分配"))
        assert decision.kind is None and decision.reason == "classification_conflict"


@pytest.mark.parametrize(
    "title,subtype,category",
    [
        ("基金年度报告", "收益分配", "基金运作"),
        ("基金收益分配公告", "季度报告", "定期报告"),
        ("公告", "收益分配", "关联交易"),
        ("基金关联交易公告", "其他", "收益分配"),
    ],
)
def test_conflicts_are_rejected_and_recorded(title, subtype, category, monkeypatch):
    row = notice(title, subtype=subtype, category=category)
    fetcher = AnnouncementFetcher({})
    monkeypatch.setattr(fetcher, "_fetch_fund_disclosures", lambda *a: [row])
    assert fetcher.fetch_announcements(["508091"]) == {"508091": []}
    diagnostic = fetcher.announcement_diagnostics["508091"]
    assert diagnostic["rejection_counts"] == {"classification_conflict": 1}
    assert diagnostic["conflicts"][0]["title"] == title
    assert diagnostic["conflicts"][0]["type"] == subtype
    assert diagnostic["conflicts"][0]["category"] == category
    assert diagnostic["conflicts"][0]["url"] == row["url"]


def test_audit_is_reit_only_and_does_not_expand_research_reports():
    assert classify_fund_notice(notice("基金年度审计报告", code="510500")).kind is None
    row = notice("基础设施基金年度审计报告")
    assert classify_fund_notice(row).kind == "annual_audit"
    assert not is_fund_report(row)
    assert not is_fund_report(notice("基金收益分配公告"))
    assert is_fund_report(notice("基金年度报告（修订版）"))


@pytest.mark.parametrize("subtype", ["其他", "持有人大会"])
def test_meeting_with_distribution_agenda_uses_ordinary_window(subtype, monkeypatch):
    row = notice("基金份额持有人大会关于收益分配议案的公告", age=8, subtype=subtype)
    assert classify_fund_notice(row).kind == "holder_meeting"
    fetcher = AnnouncementFetcher({})
    monkeypatch.setattr(fetcher, "_fetch_fund_disclosures", lambda *a: [row])
    assert fetcher.fetch_announcements(["508091"], 7, 420) == {"508091": []}
    diagnostic = fetcher.announcement_diagnostics["508091"]
    assert diagnostic["conflicts"] == []
    assert diagnostic["window_rejected_count"] == 1


@pytest.mark.parametrize(
    "title",
    [
        "基金分红期间申购及赎回的特别提示",
        "基金分红期间申购与赎回的特别提示",
        "基金分红期间申购和赎回的特别提示",
        "基金2025年度审计报告摘要",
        "基金2025年度审计报告提示性公告",
        "基金2025年审计报告摘要",
        "基金2025年审计报告提示性公告",
    ],
)
def test_additional_exclusions_do_not_leak_via_distribution_or_audit(title):
    assert classify_fund_notice(notice(title)).reason == "excluded"


@pytest.mark.parametrize(
    "subject",
    [
        "某基金管理有限公司",
        "某基金管理有限责任公司",
        "某基金管理股份有限公司",
        "基金管理人",
        "基金托管人",
    ],
)
@pytest.mark.parametrize("audit", ["年度审计报告", "年审计报告"])
def test_reit_directory_does_not_admit_manager_own_audit(subject, audit):
    row = notice(f"{subject}2025{audit}")
    assert classify_fund_notice(row).reason == "non_fund_audit"


def test_explicit_shenzhen_reit_name_can_establish_audit_subject(monkeypatch):
    row = notice("某基础设施证券投资基金2025年度审计报告", code="180101")
    assert classify_fund_notice(row).kind == "annual_audit"
    fetcher = AnnouncementFetcher({})
    monkeypatch.setattr(fetcher, "_fetch_fund_disclosures", lambda *a: [row])
    assert fetcher.get_recent_important_announcements(["180101"])["180101"] == [row]


def test_cross_midnight_preserves_actual_request_window_and_boundary(monkeypatch):
    row = notice("基金季度报告", age=7)
    start_of_run = NOW.replace(hour=23, minute=59)
    clock = Mock(wraps=datetime)
    clock.now.return_value = start_of_run
    monkeypatch.setattr(announcement_fetcher, "datetime", clock)
    fetcher = AnnouncementFetcher({})
    requests = []

    def read(code, start, end):
        requests.append((start, end))
        clock.now.return_value = NOW + timedelta(days=1)
        return [{**row, "stock_code": code}]

    monkeypatch.setattr(fetcher, "_fetch_fund_disclosures", read)
    result = fetcher.get_recent_important_announcements(["508091", "159655"], 7, 420)
    for code in ("508091", "159655"):
        assert result[code] == [{**row, "stock_code": code}]
        diagnostic = fetcher.announcement_diagnostics[code]
        assert diagnostic["coverage_end"] == "2026-12-01"
        assert diagnostic["observed_at"] == start_of_run.isoformat()
        assert diagnostic["coverage_start"] == requests[0][0].isoformat()
    assert requests == [(NOW.date() - timedelta(days=420), NOW.date())] * 2


def test_one_fund_failure_does_not_erase_other_fund_success(monkeypatch):
    row = notice("基金收益分配公告")
    fetcher = AnnouncementFetcher({})

    def read(code, *args):
        if code == "159655":
            raise ValueError("identity mismatch")
        return [row]

    monkeypatch.setattr(fetcher, "_fetch_fund_disclosures", read)
    assert fetcher.get_recent_important_announcements(["159655", "508091"]) == {
        "159655": [],
        "508091": [row],
    }
    assert not fetcher.announcement_diagnostics["159655"]["available"]
    assert fetcher.announcement_diagnostics["508091"]["available"]


@pytest.mark.parametrize("title,kind", ALLOWED)
def test_inclusive_windows_for_every_class(title, kind, monkeypatch):
    # Non-default values prove the policy uses caller windows, not literal 7/420.
    ordinary_days, dividend_days = 9, 60
    boundary = dividend_days if kind == "distribution" else ordinary_days
    rows = [notice(title, age=age) for age in (-1, 0, boundary, boundary + 1)]
    fetcher = AnnouncementFetcher({})
    monkeypatch.setattr(fetcher, "_fetch_fund_disclosures", lambda *a: rows)
    assert fetcher.fetch_announcements(["508091"], ordinary_days, dividend_days) == {
        "508091": rows[1:3]
    }
    assert fetcher.announcement_diagnostics["508091"]["window_rejected_count"] == 2


def test_selection_counts_are_exact_before_report_display_cutoff(monkeypatch):
    distributions = [notice(f"基金第{i}次收益分配公告", age=i * 20) for i in range(6)]
    raw = distributions + [
        notice("基金季度报告", age=8),
        notice("基金招募说明书"),
        notice("基金关联交易公告", subtype="收益分配"),
    ]
    fetcher = AnnouncementFetcher({})
    monkeypatch.setattr(fetcher, "_fetch_fund_disclosures", lambda *a: raw)
    assert fetcher.get_recent_important_announcements(["508091"], 7, 420) == {
        "508091": distributions[:5]
    }
    diagnostic = fetcher.announcement_diagnostics["508091"]
    assert {
        key: diagnostic[key]
        for key in (
            "source_count",
            "whitelisted_count",
            "policy_rejected_count",
            "window_rejected_count",
            "eligible_count",
            "returned_count",
            "important_count",
            "other_count",
            "selection_limit",
            "truncated_count",
        )
    } == {
        "source_count": 9,
        "whitelisted_count": 7,
        "policy_rejected_count": 2,
        "window_rejected_count": 1,
        "eligible_count": 6,
        "returned_count": 5,
        "important_count": 6,
        "other_count": 0,
        "selection_limit": 5,
        "truncated_count": 1,
    }
    assert diagnostic["available"] and diagnostic["complete"]
    assert (
        diagnostic["coverage_start"] == (NOW.date() - timedelta(days=420)).isoformat()
    )
    assert diagnostic["coverage_end"] == NOW.date().isoformat()
    assert (
        distributions[4]["date"] < "2026-10-01"
    )  # Later report cutoff is not applied.
    assert set(distributions[0]) == {
        "stock_code",
        "exchange",
        "title",
        "date",
        "url",
        "type",
        "category",
    }


def test_diagnostics_reset_between_failure_empty_success_and_no_codes(monkeypatch):
    fetcher = AnnouncementFetcher({})
    read = Mock(side_effect=[ValueError("incomplete pagination"), [], []])
    monkeypatch.setattr(fetcher, "_fetch_fund_disclosures", read)
    assert fetcher.get_recent_important_announcements(["508091"]) == {"508091": []}
    failed = fetcher.announcement_diagnostics
    state = failed["508091"]
    assert state["status"] == "unavailable" and not state["complete"]
    assert state["source_count"] is state["truncated_count"] is None
    assert "incomplete pagination" in state["error"]
    assert fetcher.get_recent_important_announcements(["508091"]) == {"508091": []}
    success = fetcher.announcement_diagnostics
    assert success["508091"]["available"]
    assert success["508091"]["error"] is None
    assert success["508091"]["source_count"] == 0
    assert success["508091"]["truncated_count"] == 0
    assert failed["508091"] == state and failed is not success
    fetcher.fetch_announcements(["159655"])
    assert set(fetcher.announcement_diagnostics) == {"159655"}
    fetcher.fetch_announcements([])
    assert fetcher.announcement_diagnostics == {}


def test_stock_important_and_other_limits_remain_mutually_exclusive(monkeypatch):
    fetcher = AnnouncementFetcher({})
    ordinary = [notice(f"其他事项{i}", code="601088") for i in range(5)]
    important = [notice(f"第{i}次分红公告", code="601088") for i in range(7)]
    monkeypatch.setattr(fetcher, "_fetch_from_sse_backup", lambda *a: ordinary)
    assert (
        fetcher.get_recent_important_announcements(["601088"])["601088"] == ordinary[:3]
    )
    monkeypatch.setattr(
        fetcher, "_fetch_from_sse_backup", lambda *a: ordinary + important
    )
    assert (
        fetcher.get_recent_important_announcements(["601088"])["601088"]
        == important[:5]
    )


class Response:
    def __init__(self, value):
        self.value = value
        self.content = json.dumps(value).encode()

    def json(self):
        return self.value

    def raise_for_status(self):
        pass


def official_http(code, *, broken=False):
    """Exercise real adapters with synthetic official-shaped response pages."""
    calls = []
    titles = ["基金第三季度报告", "基金收益分配公告", "基金招募说明书"]

    def get(url, **kwargs):
        if url.endswith("fund_stock.json"):
            return Response({"stockList": [{"code": code, "orgId": "fund-manager"}]})
        params = kwargs["params"]
        calls.append(params)
        page = params["pageHelp.pageNo"]
        rows = [
            {
                "SECURITY_CODE": code,
                "SSEDATE": "2026-12-01",
                "TITLE": title,
                "URL": f"/disclosure/fund/{i}.pdf",
                "ORG_BULLETIN_TYPE_DESC": "其他",
                "BULLETIN_TYPE_DESC": "基金运作",
            }
            for i, title in enumerate(titles)
        ]
        if broken and page > 1:
            rows = []
        return Response(
            {
                "result": rows,
                "pageHelp": {"pageNo": page, "total": len(titles) + int(broken)},
            }
        )

    def post(url, **kwargs):
        data = kwargs["data"]
        calls.append(data)
        assert data["column"] == "fund"
        assert data["stock"] == f"{code},fund-manager"
        rows = [
            {
                "secCode": code,
                "announcementTitle": title,
                "announcementId": str(i),
                "announcementTime": NOW.timestamp() * 1000,
                "adjunctUrl": f"finalpage/2026-12-01/{i}.pdf",
            }
            for i, title in enumerate(titles)
        ]
        if broken and data["pageNum"] > 1:
            rows = []
        return Response(
            {
                "announcements": rows,
                "totalAnnouncement": len(titles) + int(broken),
                "hasMore": broken,
            }
        )

    return SimpleNamespace(get=get, post=post), calls


@pytest.mark.parametrize("code", ["508091", "159655"])
def test_official_adapters_daily_reports_only_and_strict_scopes(code, monkeypatch):
    http, calls = official_http(code)
    fetcher = AnnouncementFetcher({})
    monkeypatch.setattr(fetcher, "_authority_http", lambda: http)
    for method in (
        "_enrich_announcements",
        "_fetch_from_sse_backup",
        "_fetch_from_szse_backup",
    ):
        monkeypatch.setattr(
            fetcher, method, lambda *a: pytest.fail("forbidden fund path")
        )
    fetcher.enable_content_fetching = fetcher.enable_llm_extraction = True
    result = fetcher.get_recent_important_announcements([code], 7, 420)
    assert {row["title"] for row in result[code]} == {
        "基金第三季度报告",
        "基金收益分配公告",
    }
    if code == "159655":
        assert calls[-1]["category"] == ""
    report_rows = fetcher._fetch_fund_disclosures(
        code, date(2026, 12, 1), date(2026, 12, 1), reports_only=True
    )
    assert [row["title"] for row in report_rows] == ["基金第三季度报告"]
    if code == "159655":
        assert calls[-1]["category"] == (
            "category_ndbg_jjgg;category_bndbg_jjgg;category_jdbg_jjgg;"
        )
    snapshot = fetcher.announcement_diagnostics
    state = fetcher.fetch_announcements_status(
        [code], date(2026, 12, 1), date(2026, 12, 1), observed_at=NOW
    )[code]
    assert state["available"]
    assert {row["title"] for row in state["items"]} == {
        "基金第三季度报告",
        "基金收益分配公告",
        "基金招募说明书",
    }
    assert fetcher.announcement_diagnostics is snapshot


@pytest.mark.parametrize("code", ["508091", "159655"])
def test_incomplete_official_pages_never_return_partial_success(code, monkeypatch):
    http, calls = official_http(code, broken=True)
    fetcher = AnnouncementFetcher({})
    monkeypatch.setattr(fetcher, "_authority_http", lambda: http)
    for method in ("_fetch_from_sse_backup", "_fetch_from_szse_backup"):
        monkeypatch.setattr(
            fetcher, method, lambda *a: pytest.fail("no stock fallback")
        )
    assert fetcher.get_recent_important_announcements([code]) == {code: []}
    diagnostic = fetcher.announcement_diagnostics[code]
    assert not diagnostic["available"] and not diagnostic["complete"]
    assert diagnostic["source_count"] is diagnostic["eligible_count"] is None
    assert diagnostic["truncated_count"] is None
    assert diagnostic["error"]
    assert len(calls) == 2
