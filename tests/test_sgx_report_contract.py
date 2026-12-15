"""Offline routing and transport acceptance using explicit unit fixtures."""

import json
from datetime import date

import pandas as pd
import pytest

from src.data.announcement_fetcher import AnnouncementFetcher
from src.notification.report_builders import build_daily_event_rows


def test_reit_data_requires_a_unique_current_sgd_quote():
    from src.data.sgx import reit_multiple

    session = "2026-12-14"
    row = {
        "code": "TEST",
        "stock_code": "TEST",
        "currency": "SGD",
        "price_date": session,
        "price": 2.2,
        "nav": 2,
        "p_nav": 1.1,
    }

    def read(*rows):
        return reit_multiple(
            "const sreits = " + json.dumps(rows) + ";", "TEST", session
        )

    assert read(row)["price_to_nav"] == 1.1
    assert read(dict(row, stock_code="OTHER")) == {}
    with pytest.raises(ValueError):
        read(row, row)
    for change in (
        {"currency": "USD"},
        {"price_date": "2026-12-10"},
        {"code": "OTHER"},
        {"nav": 0},
        {"p_nav": 1.25},
    ):
        with pytest.raises(ValueError):
            read(dict(row, **change))


@pytest.mark.parametrize(
    "stamp,dates",
    [
        ("2026-12-15 08:50", ("2026-12-14",)),
        ("2026-12-15 10:45", ("2026-12-14", "2026-12-15")),
        ("2026-12-15 12:15", ("2026-12-14", "2026-12-15")),
        ("2026-12-15 18:10", ("2026-12-15",)),
        ("2026-12-19 10:10", ("2026-12-18",)),
    ],
)
def test_nav_publication_date_follows_actual_sgx_session(stamp, dates):
    from src.data.sgx import reit_multiple, reit_quote_sessions

    observed = pd.Timestamp(stamp, tz="Asia/Singapore")
    sessions = reit_quote_sessions("C38U.SI", observed)
    assert sessions == dates
    row = {
        "code": "TEST",
        "stock_code": "TEST",
        "currency": "SGD",
        "price_date": dates[-1],
        "price": 2.2,
        "nav": 2,
        "p_nav": 1.1,
    }
    page = "const sreits = " + json.dumps([row])
    assert reit_multiple(page, "TEST", *sessions)["nav_quote_date"] == dates[-1]
    with pytest.raises(ValueError):
        reit_multiple(page.replace(dates[-1], "2026-12-20"), "TEST", *sessions)


def notice():
    return {
        "stock_code": "UNIT.SI",
        "exchange": "sgx",
        "title": "Financial Statements and Related Announcement::Full Yearly Results",
        "type": "Full Yearly Results",
        "date": "2026-09-28",
        "published_at": "2026-09-28T17:00:00+08:00",
        "url": "https://links.sgx.com/1.0.0/corporate-announcements/UNITTESTANNUAL",
        "document_id": "UNITTESTANNUAL",
    }


def test_strict_and_ordinary_announcements_share_sgx_and_keep_financial_category(
    monkeypatch,
):
    calls = []

    class Provider:
        def __init__(self, *args, **kwargs):
            pass

        def fetch(self, code, start, end, **kwargs):
            calls.append(code)
            return [notice()]

    monkeypatch.setattr("src.data.sgx_disclosures.SGXDisclosureProvider", Provider)
    fetcher = AnnouncementFetcher({})
    monkeypatch.setattr(fetcher, "_authority_http", lambda: None)
    strict = fetcher.fetch_announcements_status(
        ["UNIT.SI"], date(2026, 9, 1), date(2026, 11, 4)
    )
    assert strict["UNIT-SI"]["source"] == "sgx"
    assert strict["UNIT-SI"]["available"]
    notices = fetcher.get_recent_important_announcements(
        ["UNIT.SI"], 90, 420, as_of=date(2026, 11, 4)
    )
    assert any(
        "Full Yearly" in row["title"] for rows in notices.values() for row in rows
    )
    events = build_daily_event_rows(
        {"UNIT.SI": [notice()]}, {}, pd.DataFrame(), as_of=date(2026, 11, 4)
    )
    assert events[0]["category_label"] == "财报业绩"
    assert events[0]["market"] == "sg"
    assert len(calls) == 2


def test_sgx_quote_source_leaves_unsupported_fundamentals_missing(monkeypatch):
    from src.core.data_fetcher import StockDataFetcher

    fetcher = StockDataFetcher({"stocks": ["G3B.SI"]})
    monkeypatch.setattr(fetcher.web_crawler, "fetch_valuation_data", lambda _: {})
    assert all(
        value is None for value in fetcher._fetch_fundamental_data("G3B.SI").values()
    )
