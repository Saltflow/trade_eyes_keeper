from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from src.ah_quotes import (
    east_prices,
    east_secid,
    failure_reason,
    resolve_close,
    session_cutoff,
    tencent_symbol,
)
from src.data.market_calendar import resolve_market_data_cutoff
from src.data.tencent_market_history import TencentMarketHistoryProvider


@pytest.mark.parametrize(
    ("code", "listing", "symbol", "market"),
    [
        ("00883", "0883.HK", "hk00883", "HK"),
        ("600938", "600938.SS", "sh600938", "A"),
        ("003816", "003816.SZ", "sz003816", "A"),
    ],
)
def test_same_symbol_and_calendar(code, listing, symbol, market):
    assert (
        TencentMarketHistoryProvider.symbol(code) == tencent_symbol(listing) == symbol
    )
    # Midnight UTC precedes the open. Never accept the intraday bar as a close.
    for hour in (0, 10):
        now = datetime(2026, 12, 14, hour, tzinfo=timezone.utc)
        cutoff = resolve_market_data_cutoff(code, date.max, as_of=now)
        assert session_cutoff(market, now)[0] == cutoff.effective_end


def test_backup_keeps_exact_listing_date_and_currency():
    day = date(2026, 12, 14)
    chart = SimpleNamespace(
        symbol="0883.HK", currency="HKD", current_date=day, current_price=20
    )

    def fail():
        raise OSError("HTTP 403")

    args = ("0883.HK", "HKD", day)
    assert resolve_close(*args, lambda: chart, fail) == (chart, [])
    assert resolve_close(*args, fail, lambda: chart) == (chart, ["腾讯 HTTP 403"])
    for change in (
        {"currency": "CNY"},
        {"symbol": "600938.SS"},
        {"current_date": date(2026, 12, 11)},
        {"current_price": float("nan")},
    ):
        bad = SimpleNamespace(**{**vars(chart), **change})
        with pytest.raises(ValueError, match="腾讯 HTTP 403，Yahoo"):
            resolve_close(*args, fail, lambda bad=bad: bad)
    with pytest.raises(ValueError, match="冲突"):
        tencent_symbol("003816.SS")


@pytest.mark.parametrize(
    "symbol,secid",
    [("hk00006", "116.00006"), ("sh600938", "1.600938"), ("sz003816", "0.003816")],
)
def test_eastmoney_validates_identity_and_day(symbol, secid):
    assert east_secid(symbol) == secid
    day = date(2026, 12, 14)
    rows = ["2026-11-30,10,11", "2026-12-14,11,12"]
    data = {"market": int(secid.split(".")[0]), "code": symbol[2:], "klines": rows}

    def fetch(url, params, headers):
        assert params["secid"] == secid and params["fqt"] == "0"
        return SimpleNamespace(
            payload={"rc": 0, "data": data}, stale=False, refresh_failed=False
        )

    assert east_prices(symbol, day, fetch) == (12, {date(2026, 11, 30): 11})
    for invalid in (
        rows[:1],
        rows[::-1],
        rows + rows[-1:],
        [rows[0], "2026-12-14,11,NaN"],
    ):
        data["klines"] = invalid
        with pytest.raises(ValueError):
            east_prices(symbol, day, fetch)
    data.update(klines=rows, code="wrong")
    with pytest.raises(ValueError, match="证券不符"):
        east_prices(symbol, day, fetch)


def test_denied_feed_diagnostics_never_forward_a_query_string():
    for reason, status in (
        ("RemoteDisconnected", "上游断开连接"),
        ("timed out", "连接超时"),
    ):
        assert (
            failure_reason(OSError(f"https://provider.example/?key=secret {reason}"))
            == status
        )
