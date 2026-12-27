"""Failure contracts for the isolated full-pool acceptance run."""

import json
from datetime import date
from types import SimpleNamespace

import pytest
import requests

from scripts.accept_tek import failures
from src.data.content_fetcher import ContentFetcher
from src.data.fund_announcements import (
    FundAnnouncementError,
    SseFundAnnouncementProvider,
)
from src.data.web_crawler import StockWebCrawler
from src.notification.report_builders import report_data_readiness


def test_disclosures_follow_rendering_even_on_error(tmp_path, monkeypatch):
    from scripts import accept_tek

    stages = []

    def run(args, **kwargs):
        stage = args[3]
        stages.append(stage)
        return SimpleNamespace(returncode=int(stage == "reports"), stdout=b"")

    monkeypatch.setattr(accept_tek.subprocess, "run", run)
    monkeypatch.setattr(accept_tek, "run_bridge", lambda *a: stages.append("bridge"))
    monkeypatch.setattr(accept_tek, "run_integration", lambda *a: stages.append("tests"))
    issues = []
    accept_tek.execute(tmp_path, tmp_path / "config.yaml", ["510300.SS"], [], issues)
    assert sorted(stages[:3]) == ["reports", "rules", "valuation"]
    assert stages[3:] == ["disclosures", "bridge", "tests"]
    assert issues == ["reports/exit_1"]


def test_empty_pdf_pages_do_not_pass_as_announcement_text(tmp_path):
    from pypdf import PdfWriter

    from src.data.dataset_documents import extract_pdf_text
    from src.data_hub import DataHub
    from src.shared_contracts import AuthorityRef

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    original = tmp_path / "empty.pdf"
    writer.write(original)
    text = tmp_path / "old.txt"
    text.write_text("previous original", encoding="utf8")
    authority = AuthorityRef(tmp_path / "authority")
    result = extract_pdf_text(original, text, authority=authority)
    assert result["status"] == "needs_ocr" and not text.exists()
    parser = ContentFetcher({"project_root": str(tmp_path)})
    preview = parser._extract_text_from_pdf(original.read_bytes())
    assert not preview["success"] and not preview["metadata"]["pdf_has_text"]

    mixed = {"page_texts": {"1": "  ", "2": "正文"}, "sha256": "digest"}
    assert DataHub.text_view(mixed, max_pages=1)["text"] == ""
    assert DataHub.text_view(mixed)["text"] == "--- PAGE 2 ---\n正文"


@pytest.mark.parametrize("failure", ["disconnect", "denied", "tls", "limit"])
def test_transport_recovers_only_before_headers(tmp_path, monkeypatch, failure):
    fetcher = ContentFetcher({"project_root": str(tmp_path)})
    calls, waits = [], []

    def request(url, **kw):
        calls.append(url)
        if failure == "limit" or (failure == "disconnect" and len(calls) == 1):
            raise requests.ConnectionError("no headers")
        if failure == "tls":
            raise requests.exceptions.SSLError("certificate")
        response = requests.Response()
        response.status_code = 403 if failure == "denied" else 200
        response._content = b"<html>official filing</html>"
        response._content_consumed = True
        return response

    monkeypatch.setattr("src.data.content_fetcher.requests.get", request)
    fetcher.retry_delay = 0
    monkeypatch.setattr(
        "src.task_runtime.request_policy.RequestPolicy.wait",
        lambda self, url, **kw: waits.append(url),
    )
    result = fetcher._download_content("https://example.org/public/" + failure)
    assert calls == waits
    assert result["success"] is (failure == "disconnect")
    if failure == "disconnect":
        assert result["transport_retries"] == ["ConnectionError"]
        assert len(calls) == 2
    else:
        assert len(calls) == (fetcher.retry_times if failure == "limit" else 1)


@pytest.mark.parametrize("declared", [False, True])
def test_truncated_pdf_is_never_reused_as_an_original(tmp_path, monkeypatch, declared):
    fetcher = ContentFetcher({"project_root": str(tmp_path)})
    fetcher.retry_delay = 0
    full = b"%PDF-1.4\nverified\n%%EOF\n"
    replies = iter([b"%PDF-1.4\nincomplete", full])

    def request(url, **kw):
        response = requests.Response()
        response.status_code = 200
        response._content = next(replies)
        response._content_consumed = True
        if declared:
            response.headers["Content-Length"] = str(len(full))
        return response

    monkeypatch.setattr("src.data.content_fetcher.requests.get", request)
    monkeypatch.setattr(
        "src.task_runtime.request_policy.RequestPolicy.wait",
        lambda self, url, **kw: None,
    )
    url = "https://example.org/filing.pdf"
    result = fetcher._download_content(url)
    assert result["content"] == full
    assert result["transport_retries"] == ["ChunkedEncodingError"]
    assert fetcher._download_content(url)["content"] == full


def test_query_reconnect_rechecks_budget_and_does_not_repeat_other_posts():
    from unittest.mock import Mock

    from src.data.announcement_fetcher import _AnnouncementBudgetHTTP

    http = Mock()
    http.post.side_effect = [
        requests.ConnectionError(),
        "ok",
        requests.ConnectionError(),
    ]
    reader = _AnnouncementBudgetHTTP(http, None, None)
    assert reader.post("https://www.cninfo.com.cn/new/hisAnnouncement/query") == "ok"
    with pytest.raises(requests.ConnectionError):
        reader.post("https://example.org/update")
    assert http.post.call_count == 3
    reader.cancelled = Mock(side_effect=[False, True])
    http.get.side_effect = requests.Timeout()
    with pytest.raises(ValueError, match="cancelled"):
        reader.get("https://example.org/directory")
    assert http.get.call_count == 1


def test_live_history_still_needs_last_closed_bar():
    import pandas as pd

    from scripts.tek_acceptance_worker import history_window

    day = pd.Timestamp("2026-12-15 10:10", tz="Asia/Shanghai")
    frame = pd.DataFrame({"date": ["2026-12-11", "2026-12-14", "2026-12-15"]})
    r = history_window(frame, "C38U.SI", day)
    assert r["history_end"] == r["expected"] == "2026-12-14"
    assert r["history_rows"] == 2 and r["intraday_bar"] == "2026-12-15"
    gap = history_window(frame.drop(index=1), "C38U.SI", day)
    assert gap["history_end"] != gap["expected"]
    early = history_window(frame, "C38U.SI", day.replace(hour=8))
    assert early["intraday_bar"] is None and early["history_end"] != early["expected"]


def test_reit_directory_uses_its_own_bounded_query():
    start, end = date(2026, 10, 15), date(2026, 12, 15)
    calls = []

    def get(url, params, **kwargs):
        calls.append(params)
        assert url.endswith("/commonSoaQuery.do")
        assert params["fundCode"] == "508091"
        assert params["startDate"] == start.isoformat()
        assert params["endDate"] == end.isoformat()
        page = params["pageHelp.pageNo"]
        payload = {
            "sqlId": "REITS_BULLETIN",
            "pageHelp": {"total": 2, "pageNo": page},
            "result": [
                {
                    "securityCode": "508091",
                    "sseDate": "2026-11-26",
                    "title": "收益分配公告",
                    "url": f"/disclosure/fund/{page}.pdf",
                }
            ],
        }
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)

    rows = SseFundAnnouncementProvider(http_get=get, page_size=1).fetch_disclosures(
        "508091", start, end
    )
    assert len(rows) == len(calls) == 2
    assert all(r["stock_code"] == "508091" for r in rows)


@pytest.mark.parametrize(
    "change",
    [
        {"securityCode": "508092"},
        {"sseDate": "2026-11-01"},
        {"url": "https://example.org/x.pdf"},
    ],
)
def test_reit_directory_rejects_unrelated_documents(change):
    row = {
        "securityCode": "508091",
        "sseDate": "2026-11-26",
        "title": "分配",
        "url": "/fund/x.pdf",
        **change,
    }
    payload = {
        "sqlId": "REITS_BULLETIN",
        "pageHelp": {"total": 1, "pageNo": 1},
        "result": [row],
    }

    def get(*args, **kwargs):
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)

    with pytest.raises(FundAnnouncementError):
        SseFundAnnouncementProvider(http_get=get).fetch_disclosures(
            "508091", date(2026, 11, 26), date(2026, 11, 26)
        )


def test_only_edgar_filing_html_uses_document_size_limit(tmp_path):
    fetch = ContentFetcher({"project_root": str(tmp_path)})
    original = "https://www.sec.gov/Archives/edgar/data/1067983/000119312526452412/brka-20260930.htm"
    assert fetch._document_limit(original, "html") == fetch.max_pdf_size
    assert fetch.max_html_size < 6684860 < fetch._document_limit(original, "html")
    for url in (
        original.replace(".gov/", ".gov.example.org/"),
        original.replace("https:", "http:"),
        "https://www.sec.gov/other.html",
    ):
        assert fetch._document_limit(url, "html") == fetch.max_html_size


def test_complete_quotes_do_not_hide_dividend_coverage_failure():
    session = SimpleNamespace(
        config={"stocks": ["09999"]},
        stocks_data={"09999": object()},
        report_quote_quality={"quotes": {"09999": {"quote_status": "last_close"}}},
        dividend_schedule={
            "status": "partial",
            "coverage": [
                {
                    "code": "09999",
                    "source": "stored_corporate_action",
                    "status": "unavailable",
                    "error": "secret",
                }
            ],
        },
    )
    result = report_data_readiness(session)
    assert result["status"] == "not_ready"
    assert result["dividend_issues"] == [
        {"code": "09999", "source": "stored_corporate_action"}
    ]
    assert "secret" not in str(result)


@pytest.mark.parametrize(
    "code, symbol",
    [("09618", "hk09618"), ("601728", "sh601728"), ("000958", "sz000958")],
)
def test_raw_equity_history_is_a_distinct_fallback(monkeypatch, code, symbol):
    crawler = StockWebCrawler({})
    calls = []

    def get(url, **kwargs):
        if "params" not in kwargs:
            return SimpleNamespace(text="")
        param = kwargs["params"]["param"]
        calls.append(param)
        if "fqkline" in url:
            raise OSError("provider unavailable")
        assert url.endswith("/app/kline/kline")
        assert param.endswith(",800,")
        rows = [
            ["2026-12-11", "101", "101", "102", "100", "50"],
            ["2026-12-14", "101", "103", "104", "100", "50"],
        ]
        body = {"code": 0, "data": {symbol: {"day": rows}}}
        return SimpleNamespace(raise_for_status=lambda: None, text=json.dumps(body))

    monkeypatch.setattr("src.data.web_crawler.requests.get", get)
    result = crawler._fetch_historical_from_qq(code, 2)
    assert len(calls) == 2 and calls[0].endswith(",qfq")
    assert list(result["close"]) == [101, 103]


@pytest.mark.parametrize("code", ["512810", "508091", "159655"])
def test_fund_history_does_not_switch_adjustment(monkeypatch, code):
    crawler = StockWebCrawler({})
    requests = []

    def empty(*args, **kwargs):
        requests.append(kwargs)
        return []

    monkeypatch.setattr(crawler, "_qq_kline_windows", empty)
    assert crawler._fetch_historical_from_qq(code, 2).empty
    assert requests == [{}]


@pytest.mark.parametrize("stamp", ["2026/12/14 16:08:08", ""])
def test_snapshot_never_takes_the_fetch_date(monkeypatch, stamp):
    fields = ["1"] * 40
    fields[2], fields[30] = "09618", stamp
    response = SimpleNamespace(
        text='v_hk09618="' + "~".join(fields) + '";', raise_for_status=lambda: None
    )
    monkeypatch.setattr("src.data.web_crawler.requests.get", lambda *a, **k: response)
    df = StockWebCrawler({})._fetch_from_qq_international("09618", 1)
    if stamp:
        assert df.iloc[0]["date"].date() == date(2026, 12, 14)
    else:
        assert df.empty


def test_truncated_source_and_partial_catalog_block_acceptance():
    rows = [
        {
            "kind": "catalog",
            "code": "09618",
            "available": True,
            "error": False,
            "problems": [],
            "count": 2,
            "selected": 1,
        },
        {
            "kind": "document",
            "code": "09618",
            "url": "filing",
            "valid": True,
            "sha256": "a" * 64,
            "chars": 100,
            "source_complete": False,
        },
    ]
    assert {"09618/parse", "09618/document_count"} <= set(
        failures(rows, ["09618"], [], [])
    )


@pytest.mark.parametrize("kind", ["daily", "brief"])
def test_etf_needs_paired_ratios_except_inapplicable_products(kind):
    rows = [
        {
            "kind": "security",
            "report": kind,
            "code": code,
            "price": 1,
            "quote": "last_close",
            "source": "official",
            "history_end": "2026-11-02",
            "expected": "2026-11-02",
            "history_rows": 2,
            "as_of": "2026-11-02",
            "missing": [],
            "card": 1,
            "email": True,
            "pdf": True,
            "dividends": {"announcement": "available"},
            "pe": pe,
            "pb": pb,
        }
        for code, pe, pb in [
            ("512810", None, 1),
            ("159655", 10, float("nan")),
            ("518660", None, None),
        ]
    ]
    issues = failures(rows, [r["code"] for r in rows], [], [])
    assert [s for s in issues if s.endswith(("/pe", "/pb"))] == [
        f"{kind}/159655/pb",
        f"{kind}/512810/pe",
    ]


def test_empty_and_duplicate_results_cannot_cover_a_missing_security():
    rows = [
        {
            "kind": "security",
            "report": "daily",
            "code": "600036",
            "history_end": "2026-11-01",
            "expected": "2026-11-02",
            "history_rows": 2,
            "quote": "last_close",
            "price": 1,
            "as_of": "2026-11-02",
            "source": "official",
            "missing": [],
            "card": 1,
            "email": True,
            "pdf": True,
            "dividends": {"announcement": "available"},
        }
    ] * 2
    rows.append(
        {
            "kind": "catalog",
            "code": "600036",
            "available": True,
            "selected": 0,
            "error": False,
            "problems": [],
        }
    )
    result = failures(rows, ["600036", "00883"], [3], ["0006.HK"])
    assert {
        "daily/600036/count",
        "daily/00883/count",
        "daily/600036/history",
        "600036/document_count",
        "rules/receipt",
        "valuation/0006.HK/count",
    } <= set(result)


def test_research_gate_checks_each_rendered_page():
    from scripts.tek_acceptance_worker import verify_research_pages

    assert verify_research_pages("NVDA", ["NVDA 市价", "NVDA 附录"]) == 2
    for bad in ("其他证券", "NVDA \ufffd", 'NVDA {"sha256": "hidden"}'):
        with pytest.raises(ValueError):
            verify_research_pages("NVDA", ["NVDA 市价", bad])
