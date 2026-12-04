import hashlib
import html
import json
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from src.data.dividend_events import (
    DIVIDEND_EX_UNPAID,
    DIVIDEND_PENDING,
    DailyDividendEventResolver,
)


@pytest.fixture(autouse=True)
def isolated_action_store(monkeypatch, tmp_path):
    """Source parser tests must not read the developer's real PIT store."""
    from src.data.market_history import PointInTimeMarketStore

    original = PointInTimeMarketStore.__init__
    monkeypatch.setattr(
        PointInTimeMarketStore,
        "__init__",
        lambda self, *args, **kwargs: original(self, tmp_path / "pit"),
    )


class _Response:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None


def test_resolver_classifies_structured_stock_dividend_dates():
    resolver = DailyDividendEventResolver(
        {}, http_get=lambda *args, **kwargs: _Response("")
    )
    events = resolver.resolve(
        {
            "601728": [
                {
                    "llm_extracted_dividend": {
                        "success": True,
                        "cash_dividend_per_share": 0.2,
                        "ex_rights_date": "2026-09-24",
                        "payment_date": "2026-09-30",
                    }
                },
                {
                    "llm_extracted_dividend": {
                        "success": True,
                        "cash_dividend_per_share": 0.3,
                        "ex_rights_date": "2026-09-10",
                        "payment_date": "2026-09-25",
                    }
                },
            ]
        },
        pd.DataFrame([{"stock_code": "601728"}]),
        as_of=date(2026, 9, 19),
    )

    assert [item["status"] for item in events] == [
        DIVIDEND_EX_UNPAID,
        DIVIDEND_PENDING,
    ]
    assert [item["cash_per_share"] for item in events] == [0.3, 0.2]


def test_resolver_includes_etf_distribution_with_explicit_payment_dates():
    html = """
    <table><tr><th>年份</th><th>权益登记日</th><th>除息日</th>
    <th>每10份分红</th><th>分红发放日</th></tr>
    <tr><td>2026年</td><td>2026-09-20</td><td>2026-09-21</td>
    <td>每10份派现金1.2500元</td><td>2026-09-28</td></tr>
    <tr><td>2026年</td><td>2026-09-01</td><td>2026-09-02</td>
    <td>每10份派现金0.5000元</td><td>2026-09-22</td></tr></table>
    """
    resolver = DailyDividendEventResolver(
        {}, http_get=lambda *args, **kwargs: _Response(html)
    )
    events = resolver.resolve(
        {},
        pd.DataFrame([{"stock_code": "510300"}]),
        as_of=date(2026, 9, 19),
    )

    assert [(item["status"], item["cash_per_share"]) for item in events] == [
        (DIVIDEND_EX_UNPAID, 0.05),
        (DIVIDEND_PENDING, 0.125),
    ]
    assert all(item["currency"] == "CNY" for item in events)


def test_resolver_includes_hk_stock_with_explicit_ex_and_payment_dates():
    html = """
    <table><tr><td>公布日期</td><td>財政年度</td><td>事項</td><td>除淨日</td>
    <td>截止過戶日期由</td><td>截止過戶日期至</td><td>派送日</td></tr>
    <tr><td>2026/08/26</td><td>2026/12</td><td>中期息港元 0.94</td>
    <td>2026/09/10</td><td>2026/09/14</td><td>2026/09/18</td>
    <td>2026/10/16</td></tr></table>
    """
    resolver = DailyDividendEventResolver(
        {}, http_get=lambda *args, **kwargs: _Response(html)
    )
    events = resolver.resolve(
        {},
        pd.DataFrame([{"stock_code": "00883"}]),
        as_of=date(2026, 9, 19),
    )

    assert events == [
        {
            "code": "00883",
            "ex_date": "2026-09-10",
            "payment_date": "2026-10-16",
            "cash_per_share": 0.94,
            "currency": "HKD",
            "status": DIVIDEND_EX_UNPAID,
            "source": "hk_dividend_schedule",
            "cash_parse": {
                "status": "parsed",
                "reason": "parsed",
                "raw_text": "中期息港元 0.94",
            },
        }
    ]


def test_resolver_reads_yahoo_svelte_calendar_for_overseas_etf():
    ex_date = datetime(2026, 9, 24, tzinfo=timezone.utc).timestamp()
    payment_date = datetime(2026, 9, 30, tzinfo=timezone.utc).timestamp()
    payload = {
        "quoteSummary": {
            "result": [
                {
                    "calendarEvents": {
                        "exDividendDate": {"raw": ex_date},
                        "dividendDate": {"raw": payment_date},
                    }
                }
            ]
        }
    }
    page = (
        '<script data-sveltekit-fetched type="application/json">'
        + json.dumps({"status": 200, "body": json.dumps(payload)})
        + "</script>"
    )
    resolver = DailyDividendEventResolver(
        {}, http_get=lambda *args, **kwargs: _Response(page)
    )
    events = resolver.resolve(
        {},
        pd.DataFrame([{"stock_code": "VOO"}]),
        as_of=date(2026, 9, 19),
    )

    assert events == [
        {
            "code": "VOO",
            "ex_date": "2026-09-24",
            "payment_date": "2026-09-30",
            "cash_per_share": None,
            "currency": None,
            "status": DIVIDEND_PENDING,
            "source": "yahoo_calendar",
        }
    ]


def test_resolver_omits_events_without_both_state_dates():
    resolver = DailyDividendEventResolver(
        {}, http_get=lambda *args, **kwargs: _Response("")
    )
    events = resolver.resolve(
        {
            "601728": [
                {
                    "llm_extracted_dividend": {
                        "success": True,
                        "cash_dividend_per_share": 0.2,
                        "ex_rights_date": "2026-09-10",
                        "payment_date": None,
                    }
                }
            ]
        },
        pd.DataFrame([{"stock_code": "601728"}]),
        as_of=date(2026, 9, 19),
    )

    assert events == []


def test_resolver_omits_future_ex_date_without_explicit_payment_date():
    resolver = DailyDividendEventResolver(
        {}, http_get=lambda *args, **kwargs: _Response("")
    )
    events = resolver.resolve(
        {
            "601728": [
                {
                    "llm_extracted_dividend": {
                        "success": True,
                        "cash_dividend_per_share": 0.2,
                        "ex_rights_date": "2026-09-24",
                        "payment_date": None,
                    }
                }
            ]
        },
        pd.DataFrame([{"stock_code": "601728"}]),
        as_of=date(2026, 9, 19),
    )

    assert events == []


HK_FIXTURES = Path(__file__).parent / "fixtures" / "report_fixes" / "hk"


def _hk_test_resolver(description, *, ex="2026/09/10", pay="2026/10/16"):
    """Synthetic grammar cases, not purported exchange/source observations."""
    page = (
        "<table><tr><td>公布日期</td><td>事項</td><td>除淨日</td>"
        "<td>派送日</td></tr><tr><td>2026/08/26</td>"
        f"<td>{html.escape(description)}</td><td>{ex}</td><td>{pay}</td>"
        "</tr></table>"
    )
    return DailyDividendEventResolver(
        {}, http_get=lambda *args, **kwargs: _Response(page)
    )


@pytest.mark.parametrize(
    "alias,currency",
    [
        ("港元", "HKD"),
        ("港币", "HKD"),
        ("港幣", "HKD"),
        ("HKD", "HKD"),
        ("hkd", "HKD"),
        ("美元", "USD"),
        ("美金", "USD"),
        ("USD", "USD"),
        ("usd", "USD"),
        ("人民币", "CNY"),
        ("人民幣", "CNY"),
        ("CNY", "CNY"),
        ("RMB", "CNY"),
        ("rmb", "CNY"),
    ],
)
def test_hk_explicit_currency_aliases(alias, currency):
    description = f"特别息{alias} 0.185633"
    events = _hk_test_resolver(description)._hk_dividend_events(
        "00883", date(2026, 9, 19)
    )
    assert len(events) == 1
    assert events[0]["cash_per_share"] == 0.185633
    assert events[0]["currency"] == currency
    assert events[0]["cash_parse"] == {
        "status": "parsed",
        "reason": "parsed",
        "raw_text": description,
    }


@pytest.mark.parametrize(
    "description,amount,currency",
    [
        ("中期息人民幣 0.1606 或港元 0.185633", 0.185633, "HKD"),
        ("中期息港元0.185633或人民币0.1606", 0.185633, "HKD"),
        ("中期息美元 0.117", 0.117, "USD"),
        ("中期息人民币 0.1606", 0.1606, "CNY"),
        ("普通息港元0.1另加特别息港元0.2", 0.3, "HKD"),
        ("普通息港元0.1及特别息港元0.2", 0.3, "HKD"),
        ("不派普通息但派特别息港元0.2", 0.2, "HKD"),
        ("不派普通息，特别息港元0.2", 0.2, "HKD"),
        ("不派普通息；特别息港元0.2", 0.2, "HKD"),
        ("不派普通息但特別息人民幣0.1或港元0.12", 0.12, "HKD"),
        ("總額港元0.3，其中普通息港元0.1及特別息港元0.2", 0.3, "HKD"),
        ("合计美元0.3（包括普通息美元0.1及特别息美元0.2）", 0.3, "USD"),
        ("以股代息或现金港元0.2", 0.2, "HKD"),
        ("現金港元0.2或以股代息", 0.2, "HKD"),
        ("以股代息，现金替代金额港元0.2", 0.2, "HKD"),
        ("实物分派，或选择现金美元0.2", 0.2, "USD"),
        ("以股代息，参考价格港元1；现金替代金额港元0.2", 0.2, "HKD"),
        ("股息港元11.7仙", 0.117, "HKD"),
        ("股息人民币11.7分", 0.117, "CNY"),
        ("股息USD11.7 cents", 0.117, "USD"),
        ("股息USD11.7cents", 0.117, "USD"),
        ("每十股派港元1.85633", 0.185633, "HKD"),
        ("每10股派人民币1.606", 0.1606, "CNY"),
        ("港元1.85633/每10股", 0.185633, "HKD"),
        ("每十股派美元117 cents", 0.117, "USD"),
        ("每10股派普通息港元1及特别息港元2", 0.3, "HKD"),
        ("普通息每十股港元1及特别息每股港元0.2", 0.3, "HKD"),
        ("每十股普通息港元1及每股特别息港元0.2", 0.3, "HKD"),
        ("普通息港元10仙及特别息港元0.2", 0.3, "HKD"),
        ("港元 1,234.56789", 1234.56789, "HKD"),
        ("港元 .117", 0.117, "HKD"),
        ("中期息ＨＫＤ　０．１８５６３３", 0.185633, "HKD"),
    ],
)
def test_hk_explicit_cash_relationships_and_units(description, amount, currency):
    events = _hk_test_resolver(description)._hk_dividend_events(
        "00883", date(2026, 9, 19)
    )
    assert len(events) == 1
    assert events[0]["cash_per_share"] == amount
    assert events[0]["currency"] == currency
    assert events[0]["cash_parse"]["status"] == "parsed"


@pytest.mark.parametrize(
    "description,currency,status",
    [
        ("中期息 $0.117", None, "parse_failed"),
        ("中期息 0.117元", None, "parse_failed"),
        ("中期息EUR0.117", None, "parse_failed"),
        ("中期息USDT0.117", None, "parse_failed"),
        ("中期息美元0.1或人民币0.2", None, "parse_failed"),
        ("中期息美元0.1或EUR0.2", "USD", "parse_failed"),
        ("中期息人民币0.1或港元待定", "HKD", "source_amount_missing"),
        ("中期息人民币0.1或港元-0.2", "HKD", "parse_failed"),
        ("中期息港元0.1或港元0.2", "HKD", "parse_failed"),
        ("普通息港元0.1或0.2", "HKD", "parse_failed"),
        ("普通息港元0.1或待定", "HKD", "parse_failed"),
        ("港元0.1或特别息美元0.2及港元0.3", "HKD", "parse_failed"),
        ("中期息港元0.1 特别息港元0.2", "HKD", "parse_failed"),
        ("普通息港元0.1；特别息港元0.2", "HKD", "parse_failed"),
        ("普通息港元0.1及特别息美元0.2", "HKD", "parse_failed"),
        ("普通息港元0.1及特别息待定", "HKD", "parse_failed"),
        ("中期息港元待公告", "HKD", "source_amount_missing"),
        ("特别息金额待定", None, "source_amount_missing"),
        ("中期息港元", "HKD", "source_amount_missing"),
        ("中期息港元abc", "HKD", "parse_failed"),
        ("每100股派港元1", "HKD", "parse_failed"),
        ("每100股人民币1或港元2", "HKD", "parse_failed"),
        ("每十股派港元1/每股", "HKD", "parse_failed"),
        ("股息約港元0.1", "HKD", "parse_failed"),
        ("股息-HKD0.1", "HKD", "parse_failed"),
        ("股息−港元0.1", "HKD", "parse_failed"),
        ("股息負港元0.1", "HKD", "parse_failed"),
        ("股息<港元0.1", "HKD", "parse_failed"),
        ("股息预计港元0.1", "HKD", "parse_failed"),
        ("at least HKD0.1", "HKD", "parse_failed"),
        ("股息最少港元0.1", "HKD", "parse_failed"),
        ("参考价格港元0.1", "HKD", "parse_failed"),
        ("股息不少於港元0.1", "HKD", "parse_failed"),
        ("每股0.1至港元0.2", "HKD", "parse_failed"),
        ("每股0.1港元0.2", "HKD", "parse_failed"),
        ("港元約0.1，金额待定", "HKD", "parse_failed"),
        (
            "总额港元0.3，其中普通息港元0.1另加特别息港元0.2，另派额外息港元0.1",
            "HKD",
            "parse_failed",
        ),
    ],
)
def test_hk_unknown_cash_is_retained_without_guessing(description, currency, status):
    events = _hk_test_resolver(description)._hk_dividend_events(
        "00883", date(2026, 9, 19)
    )
    assert len(events) == 1
    assert events[0]["cash_per_share"] is None
    assert events[0]["currency"] == currency
    assert events[0]["cash_parse"]["status"] == status
    assert events[0]["cash_parse"]["raw_text"] == description


@pytest.mark.parametrize(
    "value",
    [
        "-0.117",
        "−0.117",
        "NaN",
        "Inf",
        "Infinity",
        "-Infinity",
        "0.1-0.2",
        "0.1–0.2",
        "0.1至0.2",
        "0.1 至 0.2",
        "0.1~0.2",
        "1.2.3",
        "1,23",
        "1_000",
        "1e3",
        "1e+3",
        "1/2",
        "1/",
        "0.1 0.2",
        "約0.1",
        "0.1%",
        "0.1萬",
        "0.1百萬",
        "0.1美元",
        "0",
        "0.000",
    ],
)
def test_hk_malformed_numbers_never_accept_a_numeric_prefix(value):
    events = _hk_test_resolver(f"中期息港元{value}")._hk_dividend_events(
        "00883", date(2026, 9, 19)
    )
    assert len(events) == 1
    assert events[0]["cash_per_share"] is None
    assert events[0]["cash_parse"]["status"] == "parse_failed"


@pytest.mark.parametrize(
    "description",
    [
        "不派第三次中期息",
        "不派普通息（去年港元0.3）",
        "不宣派股息",
        "不派普通息；不派特别息",
        "以股代息",
        "以股代息，参考价格港元1",
        "实物分派，每股价值港元1",
        "實物分派，每股派2股股份",
        "以股代息，无现金替代，参考价港元1",
        "以股代息，现金价值港元1",
        "非現金股息港元1，以股代息",
        "以股代息；現金股息金額尚未公告，参考價港元2",
        "以股代息；现金替代金额待定；参考价港元2",
        "实物分派或现金选择，预计价值港元1",
        "以股代息或现金港元待定",
        "以股代息或现金港元-1",
        "现金港元0.1或以股代息及特别息港元0.2",
    ],
)
@pytest.mark.parametrize("public", [False, True])
def test_hk_no_cash_distributions_omit_events_even_with_dates(description, public):
    assert (
        _hk_test_resolver(description)._hk_dividend_events(
            "00883", date(2026, 9, 19), public=public
        )
        == []
    )


@pytest.mark.parametrize("description", ["美元0.117", "港元待定", "港元0.1-0.2"])
def test_hk_cash_diagnostics_survive_public_schedule_pending_projection(description):
    resolver = _hk_test_resolver(description)
    stocks = pd.DataFrame([{"stock_code": "00883"}])
    direct = resolver.resolve({}, stocks, as_of=date(2026, 9, 19))
    schedule = resolver.public_schedule({}, stocks, as_of=date(2026, 9, 19))
    assert resolver.pending_events(schedule) == direct
    hk_rows = [
        row for row in schedule["events"] if row["source"] == "hk_dividend_schedule"
    ]
    assert len(hk_rows) == 1
    assert hk_rows[0]["cash_parse"] == direct[0]["cash_parse"]


def test_hk_public_payment_without_ex_date_remains_readable():
    resolver = _hk_test_resolver("美元0.117", ex="--")
    stocks = pd.DataFrame([{"stock_code": "00883"}])
    schedule = resolver.public_schedule({}, stocks, as_of=date(2026, 9, 19))
    assert len(schedule["events"]) == 1
    assert schedule["events"][0]["cash_per_share"] == 0.117
    assert schedule["events"][0]["trigger_available"] is False
    assert resolver.pending_events(schedule) == []


@pytest.mark.parametrize(
    "code,description,ex,pay,amount,currency",
    [
        ("09999", "第三次中期息美元 0.117", "2026-12-02", "2026-12-14", 0.117, "USD"),
        (
            "00728",
            "中期息人民幣 0.1606 或港元 0.185633",
            "2026-09-02",
            "2026-10-13",
            0.185633,
            "HKD",
        ),
        ("00883", "中期息港元 0.94", "2026-09-10", "2026-10-16", 0.94, "HKD"),
        (
            "01816",
            "末期息人民幣 0.086 或港元 0.09846",
            "2026-05-22",
            "2026-07-10",
            0.09846,
            "HKD",
        ),
        (
            "01339",
            "中期息人民幣 0.11 或港元 0.12791962",
            "2026-10-07",
            "2026-11-06",
            0.12791962,
            "HKD",
        ),
        (
            "01088",
            "中期息人民幣 0.98 或港元 1.139",
            "2026-10-08",
            "2026-11-23",
            1.139,
            "HKD",
        ),
        (
            "00956",
            "末期息人民幣 0.2 或港元 0.22999",
            "2026-07-03",
            "2026-08-20",
            0.22999,
            "HKD",
        ),
    ],
)
def test_hk_original_etnet_cash_samples(code, description, ex, pay, amount, currency):
    raw = (HK_FIXTURES / f"{code}_etnet_dividend.html").read_bytes()
    resolver = DailyDividendEventResolver(
        {}, http_get=lambda *args, **kwargs: _Response(raw.decode("utf-8"))
    )
    events = resolver.resolve(
        {}, pd.DataFrame([{"stock_code": code}]), as_of=date.fromisoformat(ex)
    )
    selected = [row for row in events if row["cash_parse"]["raw_text"] == description]
    assert selected == [
        {
            "code": code,
            "ex_date": ex,
            "payment_date": pay,
            "cash_per_share": amount,
            "currency": currency,
            "status": DIVIDEND_EX_UNPAID,
            "source": "hk_dividend_schedule",
            "cash_parse": {
                "status": "parsed",
                "reason": "parsed",
                "raw_text": description,
            },
        }
    ]


def test_hk_original_tencent_nonpayment_is_not_an_event():
    raw = (HK_FIXTURES / "00700_etnet_dividend.html").read_text(encoding="utf-8")
    assert "不派第三次中期息" in raw
    resolver = DailyDividendEventResolver(
        {}, http_get=lambda *args, **kwargs: _Response(raw)
    )
    assert (
        resolver.resolve(
            {}, pd.DataFrame([{"stock_code": "00700"}]), as_of=date(2026, 12, 3)
        )
        == []
    )
    public = resolver.public_schedule(
        {}, pd.DataFrame([{"stock_code": "00700"}]), as_of=date(2026, 12, 3)
    )
    assert all("不派" not in row["cash_parse"]["raw_text"] for row in public["events"])


def test_hk_original_sample_provenance_matches_bytes():
    manifest = json.loads((HK_FIXTURES / "manifest.json").read_text(encoding="utf-8"))
    assert {item["code"] for item in manifest["samples"]} == {
        "09999",
        "00728",
        "00883",
        "00700",
        "01816",
        "01339",
        "01088",
        "00956",
    }
    for item in manifest["samples"]:
        assert item["http_status"] == 200
        assert item["url"] == (
            "https://content.etnet.com.hk/content/firstshanghai/tc/quote_dividend.php?code="
            + item["code"].lstrip("0")
        )
        assert (
            hashlib.sha256((HK_FIXTURES / item["file"]).read_bytes()).hexdigest()
            == item["sha256"]
        )
        assert item["rows"]
