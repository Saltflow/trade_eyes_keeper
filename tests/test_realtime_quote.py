"""QQ 实时行情 + 数据源可用性测试"""

from unittest.mock import MagicMock, patch

import pandas as pd
import pytest


def hk_wire(symbol, stamp, *, code="09999", price="173.80"):
    fields = [""] * 48
    fields[1:6] = ["网易", code, price, "169.10", "170.70"]
    fields[30] = stamp
    fields[33:35] = ["175.20", "170.50"]
    return f'v_{symbol}="{"~".join(fields)}";'


@pytest.mark.parametrize(
    "invalid", ["missing", "mismatch", "nan", "future", "outside", "older"]
)
def test_hk_fallback_is_identified_without_mixing_prices(invalid):
    from datetime import datetime

    from src.data.web_crawler import _hk_quote

    stamp = "2026/12/14 13:06:18"
    regular = hk_wire("hk09999", "2026/12/14 11:59:59", price="172.90")
    candidate = {
        "missing": "",
        "mismatch": hk_wire("r_hk09999", stamp, code="00700"),
        "nan": hk_wire("r_hk09999", stamp, price="nan"),
        "outside": hk_wire("r_hk09999", stamp, price="200"),
        "future": hk_wire("r_hk09999", "2026/12/14 13:06:21"),
        "older": hk_wire("r_hk09999", "2026/12/14 11:55:00"),
    }[invalid]
    now = datetime.fromisoformat("2026-12-14T13:06:20+08:00")
    selected = _hk_quote(candidate + regular, "hk09999", now)
    assert selected.symbol == "hk09999"
    assert selected.number(3) == 172.90
    assert selected.source_clock == "2026/12/14 11:59:59"


def test_hk_reopening_prefers_current_stream_with_one_request(tmp_path):
    from src.data.web_crawler import StockWebCrawler

    regular = hk_wire("hk09999", "2026/11/03 11:59:59", price="172.90")
    live = hk_wire("r_hk09999", "2026/11/03 13:06:18")
    with patch("requests.get") as get:
        get.return_value.content = (regular + live).encode("gbk")
        config = {"storage": {"authority_root": str(tmp_path)}}
        result = StockWebCrawler(config).fetch_realtime_quote("09999")
        assert get.call_count == 1 and get.call_args.args[0].endswith(
            "r_hk09999,hk09999"
        )
    assert result["stock_code"] == "09999"
    assert result["source_symbol"] == "r_hk09999"
    assert result["quote_time"] == "2026-11-03T13:06:18+08:00"
    assert result["close"] == 173.8


class TestQQRealtimeQuote:
    """fetch_realtime_quote 全市场测试"""

    def _mock_qq_response(
        self,
        code="601728",
        price="6.05",
        name="中国电信",
        open_p="5.96",
        high="6.07",
        low="5.94",
        time="20260529161419",
    ):
        """模拟腾讯实时行情 API 返回字符串"""
        fields = [""] * 50
        fields[1] = name
        fields[3] = price  # 现价
        fields[4] = "5.97"  # 昨收
        fields[5] = open_p  # 今开
        fields[6] = "178950"  # 成交量
        fields[30] = time  # 时间戳
        fields[32] = "0.08"  # 涨跌幅
        fields[33] = high  # 最高
        fields[34] = low  # 最低
        fields[37] = "107740"  # 成交额
        fields[38] = "0.23"  # 换手率
        return f"v_sh{code}=" + "~".join(fields)

    @patch("requests.get")
    def test_returns_source_date_and_previous_close(self, mock_get):
        """抓取旧行情时保留源日期，不把旧报价改成今天。"""
        mock_get.return_value.text = self._mock_qq_response()
        mock_get.return_value.raise_for_status = lambda: None

        from src.data.web_crawler import StockWebCrawler

        crawler = StockWebCrawler({})
        result = crawler.fetch_realtime_quote("601728")

        assert result is not None
        assert result["date"] == "2026-05-29"
        assert result["quote_time"] == "2026-05-29T16:14:19+08:00"
        assert result["prev_close"] == 5.97
        assert result["close"] == 6.05
        assert result["open"] == 5.96
        assert result["high"] == 6.07
        assert result["low"] == 5.94
        assert result["name"] == "中国电信"

    @patch("requests.get")
    def test_returns_none_on_api_error(self, mock_get):
        """API 异常 → 返回 None"""
        mock_get.side_effect = ConnectionError("no network")

        from src.data.web_crawler import StockWebCrawler

        crawler = StockWebCrawler({})
        result = crawler.fetch_realtime_quote("601728")
        assert result is None

    @patch("requests.get")
    def test_returns_none_on_zero_close(self, mock_get):
        """close=0 → 返回 None"""
        mock_get.return_value.text = self._mock_qq_response(price="0.00")
        mock_get.return_value.raise_for_status = lambda: None

        from src.data.web_crawler import StockWebCrawler

        crawler = StockWebCrawler({})
        result = crawler.fetch_realtime_quote("601728")
        assert result is None

    @patch("requests.get")
    def test_short_response_returns_none(self, mock_get):
        """响应字段不足 → 返回 None"""
        mock_get.return_value.text = "short~response"
        mock_get.return_value.raise_for_status = lambda: None

        from src.data.web_crawler import StockWebCrawler

        crawler = StockWebCrawler({})
        result = crawler.fetch_realtime_quote("601728")
        assert result is None


@pytest.mark.parametrize(
    "returned, accepted", [("BRK.B.N", True), ("BRK.A.N", False), ("", False)]
)
def test_dotted_us_quote_checks_provider_identity(monkeypatch, returned, accepted):
    from types import SimpleNamespace

    from src.data.web_crawler import StockWebCrawler

    fields = [""] * 50
    fields[1], fields[2], fields[3], fields[4], fields[5] = (
        "Berkshire",
        returned,
        "490",
        "490",
        "490",
    )
    fields[30], fields[33], fields[34] = "20261103100000", "490", "490"
    response = MagicMock()
    fetch = MagicMock(return_value=response)
    monkeypatch.setattr("src.data_hub.quotes.fetch_tencent", fetch)
    monkeypatch.setattr(
        "src.data_hub.quotes.require_tencent_quote",
        lambda *a, **k: SimpleNamespace(fields=fields),
    )
    from datetime import datetime

    now = datetime.fromisoformat("2026-11-03T10:00:01-05:00")
    monkeypatch.setattr("src.data.web_crawler.datetime", MagicMock(now=lambda *_: now))
    secondary = MagicMock(side_effect=ValueError("no alternate"))
    monkeypatch.setattr("src.data_hub.quotes.fetch_sina_us", secondary)
    result = StockWebCrawler({}).fetch_realtime_quote("BRK.B")
    assert secondary.call_count == (0 if accepted else 1)
    assert (result is not None) is accepted
    assert fetch.call_args.args[1].endswith("q=usBRK.B")
    if accepted:
        assert result["stock_code"] == "BRK.B" and result["close"] == 490


@pytest.mark.parametrize(
    "rows,expected",
    [
        (
            [{"date": "2026-06-26", "close": 9.7}, {"date": "2026-06-29", "close": 10}],
            9.7,
        ),
        (
            [
                {"date": "2026-06-26", "close": 9.7},
                {"date": "2026-06-29", "close": 10, "prev_close": 9.8},
            ],
            9.8,
        ),
        ([{"date": "2026-06-29", "close": 10}], None),
        (
            [{"date": "2026-06-29", "close": 9.9}, {"date": "2026-06-29", "close": 10}],
            None,
        ),
        (
            [
                {"date": "2026-06-26", "close": float("nan")},
                {"date": "2026-06-29", "close": 10},
            ],
            None,
        ),
    ],
)
def test_previous_close_uses_prior_trading_bar_without_guessing(rows, expected):
    from src.core.data_fetcher import StockDataFetcher

    assert StockDataFetcher._previous_close(pd.DataFrame(rows)) == expected


def test_daily_fetch_keeps_previous_close_from_existing_history(monkeypatch):
    from src.core.data_fetcher import StockDataFetcher
    from src.data.data_source import DataSource

    fetcher = StockDataFetcher({"stocks": ["601088"]})
    fetcher._data_source = MagicMock(spec=DataSource)
    fetcher.technical_indicators.calculate_indicators = lambda frame, **kwargs: frame
    fetcher._data_source.fetch_stock_data.return_value = pd.DataFrame(
        [
            {"date": pd.Timestamp("2026-06-26"), "close": 9.7},
            {"date": pd.Timestamp("2026-06-29"), "open": 9.8, "close": 10},
        ]
    )
    monkeypatch.setattr(fetcher, "_add_extended_indicators", lambda frame: frame)
    monkeypatch.setattr(
        fetcher,
        "_fetch_fundamental_data",
        lambda code: dict.fromkeys(
            ["dividend_per_share", "pe_ratio", "pb_ratio", "roe"]
        ),
    )
    monkeypatch.setattr(fetcher, "_save_to_csv", lambda *args: None)
    quote = MagicMock(
        side_effect=AssertionError("history acquisition must not fetch report quotes")
    )
    monkeypatch.setattr(fetcher.web_crawler, "fetch_realtime_quote", quote)
    manager, session = MagicMock(), MagicMock()
    session._historical = {}
    fetcher.fetch_to_session(session, manager)
    frame = manager.update_stock_from_dataframe.call_args.args[2]
    assert frame.iloc[-1]["prev_close"] == 9.7
    assert frame.iloc[-1]["open"] == 9.8
    assert frame.iloc[-1]["close"] == 10
    quote.assert_not_called()


class TestEastmoneyRemoved:
    """Eastmoney 已从所有降级链中移除"""

    def test_no_eastmoney_in_any_chain(self):
        """验证所有市场的 data_sources 列表中不含 _fetch_from_eastmoney"""
        import inspect

        from src.data.web_crawler import StockWebCrawler

        # 读取 fetch_stock_data 方法的源码来提取 data_sources 列表
        src = inspect.getsource(StockWebCrawler.fetch_stock_data)

        # Eastmoney 方法名不应该出现在任何 data_sources 赋值中
        # 但可以出现在注释中 — 我们只关心 data_sources 列表里的引用
        # data_sources 格式: data_sources = [\n self._fetch_from_xxx,\n ...]
        # 我们检查是否有 data_sources 行包含 _fetch_from_eastmoney

        import re

        # 匹配 data_sources 定义块，直到下一个变量定义或空行
        blocks = re.findall(r"(data_sources = \[.*?\])", src, re.DOTALL)
        for block in blocks:
            assert "_fetch_from_eastmoney" not in block, (
                f"Eastmoney still in fallback chain:\n{block[:200]}"
            )


@pytest.fixture(autouse=True)
def isolated_source_authority(tmp_path, monkeypatch):
    """Each simulated provider gets durable shared state isolated from other tests."""
    monkeypatch.setenv("TRADE_EYES_AUTHORITY_ROOT", str(tmp_path / "authority"))
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        lambda *args, **kwargs: pytest.fail("test attempted live HTTP"),
    )


@pytest.mark.parametrize(
    "failure",
    [
        "range",
        "outage",
        "stale",
        "wrong_code",
        "bad_time",
        "stale_second",
        "bad_range",
        "bad_price",
        "timeout",
        "valid",
    ],
)
def test_us_quote_fallback_is_atomic(tmp_path, monkeypatch, failure):
    from datetime import datetime
    from types import SimpleNamespace

    from src.core.report_quotes import assess_quote
    from src.data.web_crawler import StockWebCrawler

    now = datetime.fromisoformat("2026-12-28T11:03:48-05:00")
    monkeypatch.setattr("src.data.web_crawler.datetime", MagicMock(now=lambda *_: now))
    first = {
        "source": "tencent",
        "stock_code": "BRK.B",
        "close": 590.62,
        "low": 588.63,
        "open": 589 if failure in ("valid", "stale") else 588.33,
        "high": 591.53,
        "amount": 888,
        "quote_time": "2026-12-28T10:01:00-05:00"
        if failure == "stale"
        else now.isoformat(),
    }
    crawler = StockWebCrawler({"storage": {"authority_root": str(tmp_path)}})
    monkeypatch.setattr(
        crawler, "_primary_quote", lambda _: None if failure == "outage" else first
    )
    fields = [""] * 27
    fields[:8] = [
        "Berkshire",
        "590.3332",
        "0.42",
        "2026-12-29 00:03:42",
        "2.4932",
        "588.33",
        "591.53",
        "588.33",
    ]
    fields[25:] = ["Dec 28 11:03AM EST", "587.84"]
    if failure == "stale_second":
        fields[3], fields[25] = "2026-12-28 23:01:00", "Dec 28 10:01AM EST"
    if failure == "bad_time":
        fields[25] = "Dec 27 11:03AM EST"
    if failure == "bad_range":
        fields[7] = "588.63"
    if failure == "bad_price":
        fields[1] = "nan"
    symbol = "brk$a" if failure == "wrong_code" else "brk$b"
    raw = f'var hq_str_gb_{symbol}="{",".join(fields)}";'.encode()
    request = MagicMock(return_value=SimpleNamespace(status_code=200, content=raw))
    if failure == "timeout":
        request.side_effect = TimeoutError()
    monkeypatch.setattr("requests.get", request)
    result = crawler.fetch_realtime_quote("BRK.B")
    if failure == "valid":
        assert result is first
        request.assert_not_called()
        return
    request.assert_called_once()
    assert request.call_args.args[0].endswith("list=gb_brk$b")
    if failure not in ("outage", "range", "stale"):
        assert result is None
        return
    assert result["source"] == "sina" and result["fallback_reason"]
    assert (
        result["amount"] is None
        and result["low"] == 588.33
        and result["close"] == 590.3332
    )
    assert result["quote_time"] == "2026-12-28T11:03:42-05:00"
    assert assess_quote("BRK.B", result, now)["quote_status"] == "realtime"

    from src.triggers.facts import load_trigger_facts
    from src.triggers.valuation_bindings import observe

    path = "quotes.BRK-B.last"
    facts = load_trigger_facts(
        {path},
        {"stocks": ["BRK.B"]},
        as_of=now,
        clock=lambda: now,
        providers={"quote": lambda _: result},
    )
    rule = {
        "condition": {"field": path, "currency": "USD"},
        "sampling": {"mode": "three_daily"},
    }
    observed, error = observe(rule, facts, now)
    assert not error and observed["currency"] == "USD"
    assert observed["source"] == "sina" and observed["last"] == result["close"]
    rule["condition"]["currency"] = "HKD"
    assert observe(rule, facts, now) == (None, "currency_mismatch")


def test_sina_us_summer_session_uses_eastern_day(tmp_path, monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace

    from src.data.web_crawler import StockWebCrawler

    now = datetime.fromisoformat("2026-07-07T13:10:05-04:00")
    monkeypatch.setattr("src.data.web_crawler.datetime", MagicMock(now=lambda *_: now))
    crawler = StockWebCrawler({"storage": {"authority_root": str(tmp_path)}})
    monkeypatch.setattr(crawler, "_primary_quote", lambda _: None)
    fields = [""] * 27
    fields[:8] = ["ETF", "21", "5", "2026-07-08 01:10:01", "1", "20", "21", "19"]
    fields[25:] = ["Jul 07 1:10PM EDT", "20"]
    raw = f'var hq_str_gb_voo="{",".join(fields)}";'.encode()
    monkeypatch.setattr(
        "requests.get",
        MagicMock(return_value=SimpleNamespace(status_code=200, content=raw)),
    )
    assert (
        crawler.fetch_realtime_quote("VOO")["quote_time"] == "2026-07-07T13:10:01-04:00"
    )
