"""Fiscal disclosures, cross-source fairness and recheck safety."""

import threading
import time
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from zoneinfo import ZoneInfo

from src.core.execution import ExecutionRuntime, ExecutionStore
from src.core.report_execution import runtime_path
from src.data.announcement_fetcher import AnnouncementFetcher
from src.data.us_announcements import SecAnnouncementProvider
from src.triggers.evaluator import event_occurrences
from src.triggers.facts import load_trigger_facts, normalize_q3_event
from src.triggers.runtime import TriggerRuntime
from src.triggers.source_health import DISCLOSURES

NOW = datetime(2026, 12, 11, 10, tzinfo=ZoneInfo("Asia/Shanghai"))


def test_independent_sources_share_deadline_and_keep_order():
    source = AnnouncementFetcher({})
    barrier = threading.Barrier(2, timeout=5)
    seen = []

    def cn(code, *args, **kwargs):
        seen.append(code)
        if len(seen) == 1:
            barrier.wait()
            raise TimeoutError("source unavailable")
        return []

    def hk(*args):
        barrier.wait()
        return []

    source._fetch_cninfo_status_window = cn
    source._hk_announcements = Mock()
    source._hk_announcements.fetch.side_effect = hk
    codes = ["601088", "00700", "600036"]
    result = source.fetch_announcements_status(
        codes, NOW.date(), NOW.date(), deadline=time.monotonic() + 10
    )
    assert list(result) == codes
    assert seen == ["601088", "600036"]
    assert [row["available"] for row in result.values()] == [False, True, True]


@pytest.mark.parametrize(
    "title,expected",
    [
        ("2026年9月30日止第三季度未經審計的財務業績公告及第三季度股息公告", True),
        ("2026年第三季度未经审核财务业绩公告", True),
        ("2026年第三季度股息公告", False),
        ("2026年第三季度業績公告公佈日期", False),
        ("2026年第三季度業績電話會議", False),
        ("2026年第三季度第三支柱报告", False),
    ],
)
def test_combined_results_only(title, expected):
    row = {
        "stock_code": "09999",
        "title": title,
        "date": "2026-11-19",
        "url": "https://example.org/a",
    }
    event = normalize_q3_event(row, "09999", observed_at=NOW)
    assert bool(event) is expected


def quarterly_provider(period="Q3", end="2026-10-25"):
    provider = SecAnnouncementProvider({}, http=Mock())
    provider._identity = Mock(return_value=("0001045810", None))
    row = {
        "exchange": "sec",
        "type": "10-Q",
        "date": "2026-12-09",
        "title": "10-Q · 季度报告",
        "stock_code": "NVDA",
        "accessionNumber": "0001045810-26-000101",
        "reportDate": end,
        "acceptanceDateTime": "2026-12-09T21:41:29.000Z",
        "url": "https://example.org/q",
    }
    provider.fetch = Mock(return_value=[row])
    fact = {
        "accn": row["accessionNumber"],
        "filed": row["date"],
        "form": "10-Q",
        "end": end,
        "fy": 2027,
        "fp": period,
    }
    items = [fact, {**fact, "fp": "Q1", "accn": "other"}]
    provider._get = Mock()
    provider._get.return_value.json.return_value = {
        "cik": 1045810,
        "facts": {"us-gaap": {"Assets": {"units": {"USD": items}}}},
    }
    return provider, items


def test_fiscal_q3_shanghai_midnight_and_both_offsets():
    provider, _ = quarterly_provider()
    (row,) = provider.fetch_quarterly("NVDA", date(2026, 12, 10), NOW.date())
    provider.fetch.assert_called_once_with("NVDA", date(2026, 12, 9), NOW.date())
    event = normalize_q3_event(row, "NVDA", observed_at=NOW)
    assert event.report_period == "2027Q3"
    assert event.publication_date == date(2026, 12, 10)
    rule = {
        "timezone": "Asia/Shanghai",
        "kind": event.kind,
        "day_offsets": [0, 1],
        "day_after_time": "09:50",
        "report_period": "Q3",
    }
    for day in [10, 11]:
        (occurrence,) = event_occurrences(
            rule, {"events": [event]}, NOW.replace(day=day)
        )
        assert occurrence["context"]["day_offset"] == day - 10
    assert provider.fetch_quarterly("NVDA", NOW.date(), NOW.date()) == []
    assert provider._get.call_count == 1


def test_september_end_can_be_a_different_fiscal_period():
    provider, _ = quarterly_provider("Q1", "2026-09-30")
    (row,) = provider.fetch_quarterly("NVDA", NOW.date().replace(day=10), NOW.date())
    assert normalize_q3_event(row, "NVDA", observed_at=NOW) is None


@pytest.mark.parametrize("mode", ["missing", "conflict", "wrong_cik", "naive"])
def test_bad_sec_data_is_not_empty_success(mode):
    provider, items = quarterly_provider()
    if mode == "missing":
        items.clear()
    elif mode == "conflict":
        items.append({**items[0], "fp": "Q2"})
    elif mode == "naive":
        provider.fetch.return_value[0]["acceptanceDateTime"] = "2026-12-09T21:41:29"
    else:
        provider._get.return_value.json.return_value["cik"] = 1
    with pytest.raises(ValueError):
        provider.fetch_quarterly("NVDA", NOW.date().replace(day=10), NOW.date())


def test_manual_recheck_validates_active_pool_and_never_evaluates(tmp_path):
    config = {"storage": {"data_dir": str(tmp_path)}, "stocks": ["00700", "09999"]}
    execution = ExecutionRuntime(ExecutionStore(runtime_path(config)))
    runtime = TriggerRuntime(
        config, execution, config_provider=lambda: config, clock=lambda: NOW
    )
    runtime.store.create(
        "user",
        {
            "event": {"kind": "announcement.q3_report"},
            "actions": [{"kind": "daily", "payload": {"chat_id": "chat"}}],
        },
        "test",
        now=NOW,
    )
    runtime.kick = Mock()
    payload = {
        "source_recheck": True,
        "dependencies": [DISCLOSURES],
        "key": runtime._facts_key({DISCLOSURES}, config, {}),
    }
    ctx = SimpleNamespace(cancel_event=threading.Event())
    statuses = {
        "00700": {
            "available": True,
            "items": [],
            "coverage_start": NOW.date().replace(day=10),
            "coverage_end": NOW.date(),
        }
    }
    runtime.fact_loader = Mock(
        return_value=load_trigger_facts(
            {DISCLOSURES},
            config,
            as_of=NOW,
            providers={"announcements": lambda *args: statuses},
        )
    )
    result = runtime._refresh_slow(payload, ctx)
    assert runtime.fact_loader.call_args.kwargs["source_recheck"] is True
    assert result.status == "partial"
    assert result.artifacts["announcement_coverage"] == {
        "00700": "available",
        "09999": "unknown",
    }
    assert (
        runtime.fact_loader.call_args.kwargs["budget_seconds"] == runtime.SLOW_SECONDS
    )
    assert (
        runtime._refresh_slow({**payload, "dependencies": []}, ctx).status == "skipped"
    )
    runtime.kick.assert_not_called()
    assert runtime._slow_snapshot is None
    assert runtime.store.actions("user") == []
