"""Offline price/time contracts; all prices below are synthetic test values."""

import json
from datetime import datetime
from unittest.mock import Mock

import pandas as pd
import pytest

from src.core.report_quotes import assess_quote, prepare_report_quotes
from src.models.schemas import SessionContext, StockPriceData
from src.notification.report_builders import report_data_readiness


def clock(value):
    return datetime.fromisoformat(value)


def quote(stamp="2026-11-06T09:54:00+08:00", **changes):
    return dict(
        {
            "quote_time": stamp,
            "close": 10,
            "open": 9,
            "prev_close": 8,
            "high": 11,
            "low": 8,
            "date": stamp[:10],
        },
        **changes,
    )


@pytest.fixture(autouse=True)
def prevent_live_http(monkeypatch):
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        lambda *args, **kwargs: pytest.fail("quote acceptance attempted live HTTP"),
    )


@pytest.mark.parametrize(
    "day,stamp,observed,bar,expected",
    [
        ("24", "11:59:59", "27T19:00:00", 10, "last_close"),
        ("24", "11:59:59", "24T12:09:59", 10, "unavailable"),
        ("24", "11:59:59", "27T19:00:00", 9, "unavailable"),
        ("24", "11:59:59", "27T19:00:00", None, "unavailable"),
        ("24", "11:59:58", "27T19:00:00", 10, "unavailable"),
        ("23", "11:59:59", "23T19:00:00", 10, "unavailable"),
        ("24", "11:59:59", "28T19:00:00", 10, "unavailable"),
    ],
)
def test_hk_half_day_requires_matching_final_bar(
    monkeypatch, day, stamp, observed, bar, expected
):
    code = "00883"
    session = SessionContext(session_id="hk-close", config={"stocks": [code]})
    source = f"2026-12-{day}T{stamp}+08:00"
    raw = quote(source, stock_code=code, source="tencent")
    rows = [[source[:10], 9, bar, 11, 8]] if bar else []
    monkeypatch.setattr("src.data.web_crawler.raw_close_bars", lambda _: rows)
    fetch = prepare_report_quotes(
        session, lambda _: raw, clock=lambda: clock(f"2026-12-{observed}+08:00")
    )
    current = session.stocks_data[code]
    assert current.quote_status == expected
    if expected == "last_close":
        assert current.close == 10 and "11:59:59" in current.quote_reason
        assert fetch(code)["snapshot_time"] == source
        assert fetch(code)["source"] == "tencent_half_day_bar"
    else:
        assert current.close is None


@pytest.mark.parametrize(
    "code,observed,stamp,expected",
    [
        (
            "601088",
            "2026-11-06T09:55:00+08:00",
            "2026-11-06T09:54:00+08:00",
            "realtime",
        ),
        ("00883", "2026-11-06T09:55:00+08:00", "2026-11-06T09:40:00+08:00", "delayed"),
        (
            "601088",
            "2026-11-06T09:55:00+08:00",
            "2026-11-05T15:00:00+08:00",
            "unavailable",
        ),
        (
            "601088",
            "2026-11-06T09:55:00+08:00",
            "2026-11-06T09:34:00+08:00",
            "unavailable",
        ),
        ("601088", "2026-11-06T12:20:00+08:00", "2026-11-06T11:29:00+08:00", "delayed"),
        (
            "601088",
            "2026-11-06T12:20:00+08:00",
            "2026-11-06T12:10:00+08:00",
            "unavailable",
        ),
        (
            "601088",
            "2026-11-07T09:55:00+08:00",
            "2026-11-06T15:00:00+08:00",
            "last_close",
        ),
        (
            "601088",
            "2026-11-06T16:00:00+08:00",
            "2026-11-06T10:00:00+08:00",
            "unavailable",
        ),
        (
            "00883",
            "2026-11-06T19:00:00+08:00",
            "2026-11-06T16:08:00+08:00",
            "last_close",
        ),
        ("VOO", "2026-11-06T09:55:00+08:00", "2026-11-05T16:00:00-05:00", "last_close"),
        ("VOO", "2026-07-06T09:55:00+08:00", "2026-07-02T16:00:00-04:00", "last_close"),
        (
            "VOO",
            "2026-11-06T09:55:00+08:00",
            "2026-11-05T18:00:00-05:00",
            "unavailable",
        ),
        (
            "601088",
            "2026-10-05T09:55:00+08:00",
            "2026-09-30T15:00:00+08:00",
            "last_close",
        ),
    ],
)
def test_exchange_sessions_holidays_lunch_and_dst(code, observed, stamp, expected):
    assert assess_quote(code, quote(stamp), clock(observed))["quote_status"] == expected


@pytest.mark.parametrize(
    "code,source,stamp",
    [
        ("601088", "tencent", "2026-11-06T12:05:47+08:00"),
        ("510300", "tencent", "2026-11-06T12:05:51+08:00"),
        ("G3B.SI", "sgx_public_delayed", "2026-11-06T12:32:00+08:00"),
    ],
)
def test_lunch_publication_is_delayed_with_original_time(code, source, stamp):
    observed = clock("2026-11-06T12:40:00+08:00")
    raw = quote(stamp, source=source)
    result = assess_quote(code, raw, observed)
    assert result["quote_status"] == "delayed"
    assert clock(result["quote_as_of"]) == clock(stamp)
    assert "非成交时间" in result["quote_reason"]
    for invalid in (
        dict(raw, source="other"),
        dict(raw, low=11),
        dict(raw, quote_time="2026-11-06T12:41:00+08:00"),
        dict(raw, quote_time="2026-11-06T10:59:00+08:00"),
    ):
        assert assess_quote(code, invalid, observed)["quote_status"] == "unavailable"
    reopened = clock("2026-11-06T13:00:01+08:00")
    assert assess_quote(code, raw, reopened)["quote_status"] == "unavailable"


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"quote_time": None}, "源时间"),
        ({"quote_time": "invalid"}, "源时间"),
        ({"quote_time": "2026-11-06T09:54:00"}, "源时间"),
        ({"quote_time": "2026-11-06T09:56:00+08:00"}, "未来"),
        ({"close": float("inf")}, "价格"),
        ({"close": float("nan")}, "价格"),
        ({"close": 0}, "价格"),
        ({"close": -1}, "价格"),
        ({"low": 20}, "高低价"),
        ({"stock_code": "600000"}, "标的不匹配"),
    ],
)
def test_unknown_invalid_or_future_quotes_fail_closed(changes, reason):
    result = assess_quote(
        "601088", quote(**changes), clock("2026-11-06T09:55:00+08:00")
    )
    assert result["quote_status"] == "unavailable"
    assert reason in result["quote_reason"]


def test_declared_delayed_feed_never_becomes_realtime():
    result = assess_quote(
        "C38U.SI",
        quote(delay_seconds=120, timestamp_kind="delayed_market_snapshot"),
        clock("2026-11-06T09:55:00+08:00"),
    )
    assert result["quote_status"] == "delayed"


@pytest.mark.parametrize(
    "code,stamp,status",
    [
        ("601088", "2026-11-06T16:14:39+08:00", "last_close"),
        ("601088", "2026-11-06T16:15:01+08:00", "unavailable"),
        ("VOO", "2026-11-05T16:00:02-05:00", "last_close"),
        ("BRK.B", "2026-11-05T16:04:49-05:00", "last_close"),
        ("BRK.B", "2026-11-05T16:05:01-05:00", "last_close"),
        ("VOO", "2026-11-05T18:00:00-05:00", "last_close"),
        ("00883", "2026-11-06T16:10:00+08:00", "last_close"),
        ("00883", "2026-11-06T16:10:01+08:00", "unavailable"),
    ],
)
def test_tencent_close_publication_window_is_bounded(code, stamp, status):
    result = assess_quote(
        code, quote(stamp, source="tencent"), clock("2026-11-06T20:00:00+08:00")
    )
    assert result["quote_status"] == status


@pytest.mark.parametrize(
    "time,status",
    [
        ("16:00:00", "last_close"),
        ("16:00:01", "last_close"),
        ("16:04:49", "last_close"),
        ("16:05:00", "last_close"),
        ("16:05:01", "last_close"),
        ("16:07:11", "last_close"),
        ("20:00:00", "last_close"),
        ("20:05:00", "last_close"),
        ("20:05:01", "unavailable"),
        ("20:30:00", "unavailable"),
        ("21:00:00", "unavailable"),
    ],
)
def test_us_after_hours_publication_cutoff_and_explanation(time, status):
    result = assess_quote(
        "BRK.B",
        quote(
            f"2026-12-03T{time}-05:00",
            source="tencent",
            stock_code="BRK.B",
            open=571.40,
            high=575.00,
            low=568.43,
            close=574.46,
        ),
        clock("2026-12-04T20:48:00+08:00"),
    )
    assert result["quote_status"] == status
    assert result["quote_reason"] == (
        "缺少最近已完成交易日的收盘报价"
        if status == "unavailable"
        else ""
        if time <= "16:05:00"
        else "盘后源时间，按最近收盘处理（可能包含盘后成交价）"
    )


@pytest.mark.parametrize(
    "day,offset,observed",
    [
        ("2026-07-02", "-04:00", "2026-07-06T09:55:00+08:00"),
        ("2026-11-27", "-05:00", "2026-11-28T09:55:00+08:00"),
    ],
)
def test_us_dst_and_early_close_use_completed_session_et_date(day, offset, observed):
    for time, status in (("20:05:00", "last_close"), ("20:05:01", "unavailable")):
        result = assess_quote(
            "BRK.B", quote(f"{day}T{time}{offset}", source="tencent"), clock(observed)
        )
        assert result["quote_status"] == status


@pytest.mark.parametrize(
    "time,warning",
    [
        ("13:05:00", ""),
        ("13:05:01", "盘后源时间，按最近收盘处理（可能包含盘后成交价）"),
    ],
)
def test_us_early_close_explanation_uses_actual_session_close(time, warning):
    result = assess_quote(
        "BRK.B",
        quote(f"2026-11-27T{time}-05:00", source="tencent"),
        clock("2026-11-28T09:55:00+08:00"),
    )
    assert (result["quote_status"], result["quote_reason"]) == ("last_close", warning)


@pytest.mark.parametrize(
    "changes,observed,reason",
    [
        ({}, "2026-12-03T16:06:00-05:00", "报价源时间在未来"),
        ({"low": 20}, "2026-12-04T20:48:00+08:00", "报价高低价关系无效"),
        ({"stock_code": "NVDA"}, "2026-12-04T20:48:00+08:00", "报价标的不匹配"),
        (
            {"source": "other"},
            "2026-12-04T20:48:00+08:00",
            "缺少最近已完成交易日的收盘报价",
        ),
        ({}, "2026-12-04T10:00:00-05:00", "报价超出本交易时段或延迟超过20分钟"),
    ],
)
def test_us_extended_window_does_not_bypass_existing_guards(changes, observed, reason):
    payload = quote("2026-12-03T16:07:11-05:00", source="tencent")
    payload.update(changes)
    result = assess_quote("BRK.B", payload, clock(observed))
    assert (result["quote_status"], result["quote_reason"]) == ("unavailable", reason)


@pytest.mark.parametrize(
    "time,status", [("09:40:00", "delayed"), ("09:39:59", "unavailable")]
)
def test_us_intraday_twenty_minute_boundary_is_unchanged(time, status):
    result = assess_quote(
        "BRK.B",
        quote(f"2026-12-04T{time}-05:00", source="tencent"),
        clock("2026-12-04T10:00:00-05:00"),
    )
    assert result["quote_status"] == status


def test_publication_grace_does_not_accept_yesterdays_quote_during_open():
    result = assess_quote(
        "601088",
        quote("2026-11-05T16:14:39+08:00", source="tencent"),
        clock("2026-11-06T09:55:00+08:00"),
    )
    assert result["quote_status"] == "unavailable"


def test_calendar_failure_is_an_explicit_gap(monkeypatch):
    monkeypatch.setattr(
        "src.core.report_quotes.resolve_market_session", Mock(side_effect=ValueError())
    )
    result = assess_quote("601088", quote(), clock("2026-11-06T09:55:00+08:00"))
    assert result["quote_status"] == "unavailable"
    assert "日历" in result["quote_reason"]


@pytest.mark.parametrize(
    "cached_at", ["2026-11-05T15:00:00+08:00", "2026-11-06T09:40:00+08:00"]
)
def test_cached_snapshot_refreshes_without_changing_history_or_retrying_gap(cached_at):
    session = SessionContext(
        session_id="synthetic", config={"stocks": ["601088", "00883"]}
    )
    old = StockPriceData(
        stock_code="601088",
        date=clock(cached_at),
        quote_time=cached_at,
        close=99,
        open=98,
        high=100,
        low=97,
        pe_ratio=12,
    )
    session.stocks_data["601088"] = old
    cached_history = pd.DataFrame(
        [{"date": pd.Timestamp(cached_at), "close": 99, "adjustment_type": "qfq"}]
    )
    history = {"601088": cached_history.copy(deep=True)}
    object.__setattr__(session, "_historical", history)
    provider = Mock(side_effect=[quote(), None, quote()])
    lookup = prepare_report_quotes(
        session, provider, clock=lambda: clock("2026-11-06T09:55:00+08:00")
    )
    assert set(session.stocks_data) == {"601088", "00883"}
    assert session.stocks_data["601088"].close == 10
    assert session.stocks_data["601088"].pe_ratio == 12
    assert session.stocks_data["00883"].close is None
    assert session._historical is history and old.close == 99
    pd.testing.assert_frame_equal(session._historical["601088"], cached_history)
    assert session.stocks_data["601088"].quote_status == "realtime"
    assert lookup("00883") is None and lookup("00883") is None
    assert provider.call_count == 2
    assert lookup("600036")["close"] == 10
    lookup("600036")
    assert provider.call_count == 3
    assert report_data_readiness(session)["status"] == "not_ready"


@pytest.mark.parametrize("price", [0.05, 0.0001, 10.123456])
def test_missing_history_does_not_prevent_valid_quote_and_low_price(price):
    session = SessionContext(session_id="low", config={"stocks": ["00883"]})
    prepare_report_quotes(
        session,
        lambda _: quote(
            close=price, open=price, high=price, low=price, prev_close=price
        ),
        clock=lambda: clock("2026-11-06T09:55:00+08:00"),
    )
    assert session.stocks_data["00883"].close == price
    assert report_data_readiness(session)["status"] == "ready"


def test_invalid_optional_volume_does_not_abort_other_quotes():
    session = SessionContext(
        session_id="volume", config={"stocks": ["601088", "00883"]}
    )
    prepare_report_quotes(
        session,
        lambda _: quote(volume="bad", amount=float("inf"), turnover=-1),
        clock=lambda: clock("2026-11-06T09:55:00+08:00"),
    )
    assert len(session.stocks_data) == 2
    for row in session.stocks_data.values():
        assert row.close == 10
        assert row.volume is None and row.amount is None and row.turnover is None


def test_missing_previous_close_is_not_repaired_from_old_bar():
    session = SessionContext(session_id="missing", config={"stocks": ["601088"]})
    session.stocks_data["601088"] = StockPriceData(
        stock_code="601088", close=99, prev_close=88
    )
    prepare_report_quotes(
        session,
        lambda _: quote(prev_close=None),
        clock=lambda: clock("2026-11-06T09:55:00+08:00"),
    )
    row = session.stocks_data["601088"]
    assert row.close == 10 and row.prev_close is None and row.change_pct is None
    assert report_data_readiness(session)["status"] == "not_ready"


def test_brief_channels_keep_closed_markets_gaps_and_source_previous_close(
    monkeypatch, tmp_path
):
    from src.notification.email_notifier import EmailNotifier
    from src.notification.feishu_notifier import FeishuNotifier
    from src.notification.telegram_notifier import TelegramNotifier

    pool = ["601728", "VOO", "00883"]
    session = SessionContext(session_id="channels", config={"stocks": pool})
    quotes = {
        "601728": quote(close=6.1, open=6, high=6.2, low=5.9, prev_close=5.97),
        "VOO": quote("2026-11-05T16:00:00-05:00"),
        "00883": None,
    }
    prepare_report_quotes(
        session, quotes.get, clock=lambda: clock("2026-11-06T09:55:00+08:00")
    )
    assert set(session.get_all_dataframe()["stock_code"]) == set(pool)
    assert session.stocks_data["VOO"].quote_status == "last_close"
    assert session.stocks_data["00883"].close is None

    email = EmailNotifier({"email": {"archive_dir": str(tmp_path / "mail")}})
    send = Mock(return_value={"status": "sent"})
    monkeypatch.setattr(email, "_send_email", send)
    monkeypatch.setattr(email, "_get_server_info", dict)
    email.send_brief_report(session, {"label": "版式测试"})
    html = send.call_args.args[1]
    assert "<th>前收</th>" in html and "<td>5.97</td>" in html

    feishu = FeishuNotifier({})
    send_card = Mock(return_value=(True, "offline"))
    monkeypatch.setattr(feishu, "_send_card", send_card)
    feishu.send_brief_report(session, {"label": "版式测试"})
    card = send_card.call_args.args[0]
    elements = card["card"]["body"]["elements"]
    table = next(element for element in elements if element["tag"] == "table")
    columns = {column["display_name"]: column["name"] for column in table["columns"]}
    rows = {row[columns["代码"]]: row for row in table["rows"]}
    assert set(rows) == set(pool)
    assert rows["601728"][columns["前收"]] == "5.97"
    assert rows["00883"][columns["前收"]] == "—"

    for output in (
        html,
        json.dumps(card, ensure_ascii=False),
        str(TelegramNotifier({})._prepare_brief_report(session, {})),
    ):
        assert all(code in output for code in pool)
        assert "最近收盘" in output and "缺口" in output
        assert "前收" in output and "5.97" in output


def test_assessment_uses_end_of_collection_clock():
    session = SessionContext(session_id="slow", config={"stocks": ["601088", "00883"]})
    clocks = iter(
        [
            clock("2026-11-06T09:55:00+08:00"),
            clock("2026-11-06T10:20:00+08:00"),
            clock("2026-11-06T10:20:00+08:00"),
        ]
    )
    prepare_report_quotes(session, lambda _: quote(), clock=lambda: next(clocks))
    assert all(
        row.quote_status == "unavailable" for row in session.stocks_data.values()
    )


def test_all_missing_is_failed_but_delivery_acknowledgement_is_retained():
    from main import _report_delivery_result

    session = SessionContext(session_id="empty", config={"stocks": ["601088"]})
    prepare_report_quotes(
        session, lambda _: None, clock=lambda: clock("2026-11-06T09:55:00+08:00")
    )
    result = _report_delivery_result(
        {"status": "succeeded", "deliveries": {"email": {"status": "sent"}}}, session
    )
    assert result.status == "failed"
    assert result.deliveries["email"]["status"] == "sent"


@pytest.mark.parametrize(
    "cash,day,expected",
    [
        (0.003, "2026-12-15", "last_close"),
        (0.002, "2026-12-15", "unavailable"),
        (0.003, "2026-12-14", "unavailable"),
        (None, "2026-12-15", "unavailable"),
    ],
)
def test_preopen_uses_whole_close_only_with_confirmed_ex_cash(
    monkeypatch, cash, day, expected
):
    from src.data.dividend_events import DailyDividendEventResolver

    code = "159209"
    session = SessionContext(session_id="auction", config={"stocks": [code]})
    rows = [
        ["2026-12-11", 1.08, 1.081, 1.09, 1.07],
        ["2026-12-14", 1.079, 1.091, 1.096, 1.079],
    ]
    monkeypatch.setattr("src.data.web_crawler.raw_close_bars", lambda _: rows)
    monkeypatch.setattr(
        DailyDividendEventResolver,
        "_mainland_fund_events",
        lambda *a, **kw: [{"currency": "CNY", "ex_date": day, "cash_per_share": cash}],
    )
    raw = quote(
        "2026-12-15T09:13:27+08:00",
        source="tencent",
        stock_code=code,
        open=None,
        low=None,
        high=None,
        prev_close=1.088,
        close=1.088,
    )
    prepare_report_quotes(
        session, lambda _: raw, clock=lambda: clock("2026-12-15T09:13:38+08:00")
    )
    current = session.stocks_data[code]
    assert current.quote_status == expected
    if expected == "last_close":
        assert (current.close, current.prev_close, current.open) == (
            1.091,
            1.081,
            1.079,
        )
        assert current.quote_time.startswith("2026-12-14")
        assert "除息" in current.quote_reason
    else:
        assert current.close is None


def test_preopen_requires_matching_days_and_never_replaces_live_quotes(monkeypatch):
    from src.core.report_quotes import _preopen_bar

    code = "601318"
    bars = [["2026-12-11", 52, 53, 54, 52], ["2026-12-14", 54, 55, 56, 53]]
    provider = Mock(return_value=bars)
    monkeypatch.setattr("src.data.web_crawler.raw_close_bars", provider)
    raw = quote(
        "2026-12-15T09:13:27+08:00",
        source="tencent",
        stock_code=code,
        open=None,
        low=None,
        high=None,
        prev_close=55,
        close=56,
    )
    assert _preopen_bar(code, raw, clock("2026-12-15T09:31:00+08:00")) is raw
    provider.assert_not_called()
    early = clock("2026-12-15T09:14:00+08:00")
    assert _preopen_bar(code, raw, early)["close"] == 55
    bars.pop()
    with pytest.raises(ValueError):
        _preopen_bar(code, raw, early)


@pytest.mark.parametrize(
    "mode", ["confirmed", "conflict", "stale", "missing", "traded"]
)
def test_zero_trade_bulletin_keeps_close_out_of_live_rules(tmp_path, monkeypatch, mode):
    from src.data.market_calendar import resolve_market_session
    from src.data.web_crawler import StockWebCrawler
    from src.triggers.facts import _quote_facts

    code = "159655"
    raw = [""] * 48
    raw[1:7] = ["ETF", code, "1.915", "1.915", "0.000", "0"]
    raw[30] = "20261215094321"
    raw[33:35] = ["0.000", "0.000"]
    raw[37] = "0"
    if mode == "missing":
        raw[37] = ""
    if mode == "traded":
        raw[3] = raw[5] = raw[33] = raw[34] = "1.899"
        raw[6] = "1"
    response = Mock(content=('v_sz159655="' + "~".join(raw) + '";').encode())
    monkeypatch.setattr("requests.get", Mock(return_value=response))
    settings = {"storage": {"authority_root": str(tmp_path)}}
    q = StockWebCrawler(settings).fetch_realtime_quote(code)
    assert q and bool(q.get("no_trade")) == (mode not in ("missing", "traded"))
    rows = [
        ["2026-12-11", 1.89, 1.887, 1.897, 1.874],
        ["2026-12-14", 1.9, 1.915, 1.923, 1.9],
    ]
    if mode == "conflict":
        rows.append(["2026-12-15", 1.9, 1.9, 1.9, 1.9])
    monkeypatch.setattr("src.data.web_crawler.raw_close_bars", lambda _: rows)
    now = clock(
        "2026-12-15T10:05:00+08:00" if mode == "stale" else "2026-12-15T09:44:00+08:00"
    )
    session = SessionContext(session_id="first", config={"stocks": [code]})
    prepare_report_quotes(session, lambda _: q, clock=lambda: now)
    current = session.stocks_data[code]
    facts = _quote_facts(
        code,
        q,
        now=now,
        observed=now,
        session_provider=resolve_market_session,
        max_age=120,
        sampled=True,
    )
    last = facts["quotes.159655.last"]
    if mode == "traded":
        assert current.quote_status == "realtime" and current.close == 1.899
        assert last.status == "sampled"
        return
    if mode == "missing":
        assert "open" in current.quote_missing_fields
        return
    assert (
        last.status == "stale"
        and not last.comparable
        and not facts["quotes.159655.fresh"].value
    )
    if mode == "confirmed":
        assert current.quote_status == "last_close" and current.close == 1.915
        assert "尚无成交" in current.quote_reason
        assert current.quote_time.startswith("2026-12-14")
    else:
        assert current.quote_status == "unavailable"
