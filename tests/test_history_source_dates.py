from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from src.data.data_source import DataSource


@pytest.fixture
def market(tmp_path, monkeypatch):
    source = DataSource({"storage": {"cache_dir": str(tmp_path)}})
    calendar = SimpleNamespace(effective_end=date(2026, 12, 30))
    monkeypatch.setattr(
        "src.data.market_calendar.resolve_market_data_cutoff",
        lambda *args, **kwargs: calendar,
    )
    series = pd.DataFrame(
        {"date": pd.date_range("2026-12-28", periods=3), "close": [1, 2, 3]}
    )
    prior = pd.DataFrame({"date": [pd.Timestamp("2026-12-25")], "close": [0.9]})
    stale = pd.concat([prior, series.iloc[:2]], ignore_index=True)
    feeds = {"_fetch_from_qq": stale, "_fetch_from_sina": series}
    calls = []

    def read(code, days, source_name=None):
        name = source_name or "_fetch_from_qq"
        calls.append((name, days))
        source._web_crawler._last_source_name = name
        return feeds[name]

    source._web_crawler = SimpleNamespace(fetch_stock_data=read)
    return source, feeds, calls, calendar


def test_missing_session_replaces_whole_series(market):
    source, feeds, calls, _ = market
    result = source._fetch_with_verify("510300", 760)
    assert result is feeds["_fetch_from_sina"]
    assert calls[:2] == [("_fetch_from_qq", 760), ("_fetch_from_sina", 760)]
    assert source.web_crawler._last_source_name == "_fetch_from_sina"


def test_both_stale_no_fake_bar(market):
    source, feeds, _, _ = market
    feeds["_fetch_from_sina"] = feeds["_fetch_from_qq"]
    assert source._fetch_with_verify("180603", 760).empty


def test_before_close_compare_matching_dates_only(market):
    source, feeds, calls, calendar = market
    calendar.effective_end = date(2026, 12, 29)
    assert source._fetch_with_verify("512810", 760) is feeds["_fetch_from_qq"]
    assert calls == [("_fetch_from_qq", 760), ("_fetch_from_sina", 5)]


def test_price_mismatch_retries_other_source_not_original(market):
    source, feeds, calls, _ = market
    feeds["_fetch_from_qq"] = feeds["_fetch_from_sina"].copy()
    feeds["_fetch_from_qq"].loc[1, "close"] = 4
    source._fetch_with_verify("510300", 760)
    assert calls[2] == ("_fetch_from_sina", 760)
