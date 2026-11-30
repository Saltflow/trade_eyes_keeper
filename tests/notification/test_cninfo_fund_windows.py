"""Offline replay of a fund API that ignores pageNum without a category."""

import json
import socket
from datetime import date, datetime, timedelta
from unittest.mock import Mock

import pytest
from zoneinfo import ZoneInfo

from src.data import announcement_fetcher
from src.data.announcement_fetcher import AnnouncementFetcher
from src.data.fund_announcements import (
    CninfoFundAnnouncementProvider,
    FundAnnouncementError,
)

START = date(2026, 11, 1)
END = date(2026, 11, 4)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("network is forbidden in date-window unit tests")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


class Response:
    def __init__(self, payload):
        self.payload = payload
        self.content = json.dumps(payload).encode()

    def json(self):
        return self.payload

    def raise_for_status(self):
        pass


def row(day, identity, **updates):
    return {
        "secCode": "159655",
        "announcementTitle": "基金收益分配公告",
        "announcementId": identity,
        "announcementTime": datetime.combine(
            day, datetime.min.time(), ZoneInfo("Asia/Shanghai")
        ).timestamp()
        * 1000,
        "adjunctUrl": f"finalpage/{identity}.PDF",
        **updates,
    }


class IgnoredPageServer:
    def __init__(self, rows, capacity=2):
        self.rows = rows
        self.capacity = capacity
        self.calls = []

    def get(self, url, **kwargs):
        assert url.endswith("fund_stock.json")
        return Response({"stockList": [{"code": "159655", "orgId": "fund-org"}]})

    def post(self, url, **kwargs):
        data = kwargs["data"]
        self.calls.append(dict(data))
        assert data["stock"] == "159655,fund-org"
        assert data["column"] == "fund"
        left, right = map(date.fromisoformat, data["seDate"].split("~"))
        rows = [
            r
            for r in self.rows
            if left
            <= datetime.fromtimestamp(
                r["announcementTime"] / 1000, ZoneInfo("Asia/Shanghai")
            ).date()
            <= right
        ]
        # Deliberately ignore pageNum, matching the unfiltered official endpoint.
        return Response(
            {
                "announcements": rows[: self.capacity],
                "totalAnnouncement": len(rows),
                "hasMore": len(rows) > self.capacity,
            }
        )


def four_days():
    return [row(START + timedelta(days=i), str(i)) for i in range(4)]


def test_recursive_windows_include_all_boundaries_and_never_turn_pages():
    http = IgnoredPageServer(four_days(), capacity=1)
    result = CninfoFundAnnouncementProvider(http=http, max_pages=1).fetch(
        "159655", START, END
    )
    assert [r["announcement_id"] for r in result] == ["3", "2", "1", "0"]
    assert [c["seDate"] for c in http.calls] == [
        "2026-11-01~2026-11-04",
        "2026-11-01~2026-11-02",
        "2026-11-01~2026-11-01",
        "2026-11-02~2026-11-02",
        "2026-11-03~2026-11-04",
        "2026-11-03~2026-11-03",
        "2026-11-04~2026-11-04",
    ]
    assert {c["pageNum"] for c in http.calls} == {1}
    assert {c["category"] for c in http.calls} == {""}


@pytest.mark.parametrize("more,total", [(False, 2), (True, 1), (True, 2)])
def test_either_incomplete_signal_splits_and_single_day_fails(more, total):
    http = IgnoredPageServer([])

    def post(url, **kwargs):
        data = kwargs["data"]
        http.calls.append(dict(data))
        left = date.fromisoformat(data["seDate"].split("~")[0])
        return Response(
            {
                "announcements": [row(left, "one")],
                "totalAnnouncement": total,
                "hasMore": more,
            }
        )

    http.post = post
    with pytest.raises(FundAnnouncementError, match="cninfo_fund_window_exceeds_page"):
        CninfoFundAnnouncementProvider(http=http).fetch("159655", START, END)
    assert [c["seDate"] for c in http.calls] == [
        "2026-11-01~2026-11-04",
        "2026-11-01~2026-11-02",
        "2026-11-01~2026-11-01",
    ]


def test_cross_slice_url_dedup_precedes_diagnostic_counts(monkeypatch):
    rows = four_days()
    rows[2]["adjunctUrl"] = rows[0]["adjunctUrl"]
    http = IgnoredPageServer(rows, capacity=2)
    fetcher = AnnouncementFetcher({})
    monkeypatch.setattr(fetcher, "_authority_http", lambda: http)
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 11, 4, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(announcement_fetcher, "datetime", clock)
    result = fetcher.get_recent_important_announcements(["159655"], 3, 3)
    assert [r["announcement_id"] for r in result["159655"]] == ["3", "1", "0"]
    state = fetcher.announcement_diagnostics["159655"]
    assert state["available"] is state["complete"] is True
    for name in (
        "source_count",
        "whitelisted_count",
        "eligible_count",
        "returned_count",
    ):
        assert state[name] == 3
    assert state["truncated_count"] == 0
    strict = fetcher.fetch_announcements_status(["159655"], START, END)["159655"]
    assert strict["available"] is True
    assert len(strict["items"]) == 3
    assert fetcher.announcement_diagnostics["159655"] is state


def test_failure_after_complete_slice_discards_all_results(monkeypatch):
    rows = [row(START, "ok"), row(END, "a"), row(END, "b")]
    http = IgnoredPageServer(rows, capacity=1)
    fetcher = AnnouncementFetcher({})
    monkeypatch.setattr(fetcher, "_authority_http", lambda: http)
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 11, 4, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(announcement_fetcher, "datetime", clock)
    monkeypatch.setattr(
        fetcher, "_fetch_from_szse_backup", lambda *a: pytest.fail("no stock fallback")
    )
    assert fetcher.fetch_announcements(["159655"], 3, 3) == {"159655": []}
    state = fetcher.announcement_diagnostics["159655"]
    assert state["available"] is state["complete"] is False
    assert state["source_count"] is state["truncated_count"] is None
    assert state["error"] == "FundAnnouncementError: cninfo_fund_window_exceeds_page"
    strict = fetcher.fetch_announcements_status(["159655"], START, END)["159655"]
    assert strict["available"] is False
    assert strict["items"] == []


def test_request_budget_fails_closed_at_exact_limit(monkeypatch):
    http = IgnoredPageServer(four_days(), capacity=1)
    provider = CninfoFundAnnouncementProvider(http=http)
    monkeypatch.setattr(provider, "MAX_WINDOW_REQUESTS", 3)
    with pytest.raises(FundAnnouncementError, match="window_request_limit_exceeded"):
        provider.fetch("159655", START, END)
    assert len(http.calls) == 3


@pytest.mark.parametrize("parent_total", [3, 5])
def test_parent_child_raw_count_conflict_is_not_complete(parent_total):
    http = IgnoredPageServer(four_days(), capacity=2)
    original = http.post

    def post(url, **kwargs):
        response = original(url, **kwargs)
        if len(http.calls) == 1:
            response.payload["totalAnnouncement"] = parent_total
        return response

    http.post = post
    with pytest.raises(FundAnnouncementError, match="window_total_changed"):
        CninfoFundAnnouncementProvider(http=http).fetch("159655", START, END)
    assert len(http.calls) == 3


@pytest.mark.parametrize(
    "change,error",
    [
        ({"secCode": "159915"}, "identity_mismatch"),
        ({"adjunctUrl": "https://evil.test/file.pdf"}, "invalid_url"),
        ({"adjunctUrl": "https://user@static.cninfo.com.cn/file.pdf"}, "invalid_url"),
        ({"adjunctUrl": "finalpage/file.html"}, "invalid_url"),
        ({"announcementTime": None}, "publication_time_missing"),
        ({"announcementTime": row(END, "x")["announcementTime"]}, "outside_window"),
    ],
)
def test_each_slice_validates_rows_even_when_parent_was_valid(change, error):
    http = IgnoredPageServer(four_days(), capacity=2)
    original = http.post

    def post(url, **kwargs):
        response = original(url, **kwargs)
        if len(http.calls) == 2:
            response.payload["announcements"][0] = {
                **response.payload["announcements"][0],
                **change,
            }
        return response

    http.post = post
    with pytest.raises(FundAnnouncementError, match=error):
        CninfoFundAnnouncementProvider(http=http).fetch("159655", START, END)
    assert len(http.calls) == 2


@pytest.mark.parametrize(
    "payload",
    [
        {"announcements": [], "totalAnnouncement": True, "hasMore": False},
        {"announcements": [], "totalAnnouncement": 0, "hasMore": 0},
        {"announcements": [], "totalAnnouncement": -1, "hasMore": False},
        {
            "announcements": [row(START, "one")],
            "totalAnnouncement": 0,
            "hasMore": False,
        },
        {"announcements": None, "totalAnnouncement": 1, "hasMore": True},
    ],
)
def test_invalid_slice_counts_fail_without_splitting(payload):
    http = IgnoredPageServer([])
    http.post = Mock(return_value=Response(payload))
    with pytest.raises(FundAnnouncementError, match="pagination_invalid"):
        CninfoFundAnnouncementProvider(http=http).fetch("159655", START, END)
    assert http.post.call_count == 1


@pytest.mark.parametrize("batch", [[], None])
def test_explicit_empty_window_succeeds(batch):
    http = IgnoredPageServer([])
    http.post = Mock(
        return_value=Response(
            {"announcements": batch, "totalAnnouncement": 0, "hasMore": False}
        )
    )
    assert CninfoFundAnnouncementProvider(http=http).fetch("159655", START, END) == []
    assert http.post.call_count == 1


def test_within_slice_duplicate_remains_invalid():
    same = row(START, "same")
    http = IgnoredPageServer([same, same])
    with pytest.raises(FundAnnouncementError, match="repeated_or_invalid_url"):
        CninfoFundAnnouncementProvider(http=http).fetch("159655", START, END)


def test_nonempty_category_keeps_existing_request_and_validation(monkeypatch):
    http = IgnoredPageServer([row(START, "one")])
    provider = CninfoFundAnnouncementProvider(http=http)
    monkeypatch.setattr(
        provider,
        "_fetch_windows",
        lambda *a: pytest.fail("category path must not split"),
    )
    category = "category_ndbg_jjgg;"
    assert len(provider.fetch("159655", START, END, category=category)) == 1
    assert len(http.calls) == 1
    assert http.calls[0]["category"] == category
    assert http.calls[0]["seDate"] == "2026-11-01~2026-11-04"
    # Inconsistent hasMore remains an error, never a reason to split this path.
    http.post = Mock(
        return_value=Response(
            {
                "announcements": [row(START, "one")],
                "totalAnnouncement": 1,
                "hasMore": True,
            }
        )
    )
    with pytest.raises(FundAnnouncementError, match="pagination_invalid"):
        provider.fetch("159655", START, END, category=category)
    assert http.post.call_count == 1
