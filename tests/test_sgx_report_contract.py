"""Offline routing and transport acceptance using explicit unit fixtures."""

from datetime import date

import pandas as pd

from src.data.announcement_fetcher import AnnouncementFetcher
from src.notification.report_builders import build_daily_event_rows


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


def test_sgx_quote_source_leaves_unsupported_fundamentals_missing():
    from src.core.data_fetcher import StockDataFetcher

    fetcher = StockDataFetcher({"stocks": ["G3B.SI"]})
    assert all(
        value is None for value in fetcher._fetch_fundamental_data("G3B.SI").values()
    )
