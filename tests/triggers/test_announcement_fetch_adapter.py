"""Offline S2b contracts; real strict method with provider stubs and real P/N/B titles."""

import json
import sqlite3
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
import requests

from src.data.announcement_fetcher import AnnouncementFetcher
from src.triggers.announcement_dependencies import (
    AnnouncementRuleBinding,
    plan_announcement_dependencies,
)
from src.triggers.announcement_fetch_adapter import (
    collect_with_fetcher,
    make_fetch,
    normalize_source_time,
)
from src.triggers.announcement_identity import (
    confirm_rule_identities,
    preview_rule_identities,
)
from src.triggers.announcement_keywords import NORMALIZATION_VERSION, load_catalog
from src.triggers.announcement_rule_schema import normalize_announcement_rule

NOW = datetime.fromisoformat("2026-12-10T19:00:00+08:00")
VERSION = "asset-topics-2026-12-10-v2"
RECORDS = {
    "000958": {"market": "A", "security_type": "company", "exchange": "SZSE"},
    "601088": {"market": "A", "security_type": "company", "exchange": "SSE"},
    "510880": {"market": "A", "security_type": "fund", "exchange": "SSE"},
    "00700": {"market": "HK", "security_type": "company", "exchange": "HKEX"},
    "D05.SI": {"market": "SGX", "security_type": "company", "exchange": "SGX"},
    "AAPL": {"market": "US", "security_type": "company", "exchange": "NASDAQ"},
}


@pytest.fixture(autouse=True)
def forbid_network_and_db(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("S2b acceptance must never use real network or DB")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)


def binding(symbols=("000958",), *, ref="r1", records=None, config=None, **event):
    event = {
        "kind": "announcement.classified",
        "policy_version": "announcement_v1",
        "selection": "keyword",
        "keywords": ["资产注入"],
        "synonyms_version": "literal-only",
        "normalization_version": NORMALIZATION_VERSION,
        **event,
    }
    if symbols is not None:
        event["symbols"] = list(symbols)
    spec = normalize_announcement_rule(
        {"event": event},
        catalog=load_catalog(VERSION) if event["synonyms_version"] == VERSION else None,
    )
    preview = preview_rule_identities(
        spec,
        config or {},
        observed_at=NOW,
        records=RECORDS if records is None else records,
    )
    confirmed = confirm_rule_identities(
        preview,
        expected_preview_hash=preview.sha256,
        accepted=True,
        confirmed_by="synthetic-user",
        confirmed_at=NOW,
    )
    return AnnouncementRuleBinding(ref, spec, confirmed)


class NoConfigReads(dict):
    def get(self, *args, **kwargs):
        pytest.fail("empty or explicit plan must not read config pool")


class FakeFetcher:
    def __init__(self, response):
        self.response, self.calls = response, []

    def fetch_announcements_status(self, codes, start, end, *, observed_at):
        self.calls.append((codes, start, end, observed_at))
        return (
            self.response(codes, start, end)
            if callable(self.response)
            else self.response
        )


def row(**changes):
    return {
        "stock_code": "000958",
        "exchange": "cninfo",
        "title": "资产注入公告",
        "date": "2026-12-10",
        "published_at": "2026-12-10T00:00:00+08:00",
        "url": "https://example.test/synthetic.pdf",
        "announcement_id": "synthetic",
        **changes,
    }


def status(
    items,
    *,
    source="cninfo",
    start=date(2026, 12, 9),
    end=date(2026, 12, 10),
    **changes,
):
    return {
        "available": True,
        "items": items,
        "error": None,
        "source": source,
        "coverage_start": start,
        "coverage_end": end,
        "observed_at": NOW,
        **changes,
    }


def run(fetcher, *rules, config=None, slot=NOW):
    return collect_with_fetcher(
        {} if config is None else config,
        rules,
        slot_at=slot,
        fetcher_factory=lambda: fetcher,
    )


@pytest.mark.parametrize(
    "case", ["zero", "legacy", "paused", "non_slot", "missing_identity"]
)
def test_empty_plan_never_constructs_fetcher_reads_pool_or_clock(case):
    def forbidden():
        pytest.fail("factory/clock called on empty plan")

    rules, slot = [], NOW
    if case == "legacy":
        rules = [AnnouncementRuleBinding("old", {"condition": {}})]
    elif case == "paused":
        rules = [replace(binding(None, config={"stocks": ["000958"]}), state="paused")]
    elif case == "non_slot":
        rules, slot = (
            [binding(None, config={"stocks": ["000958"]})],
            NOW.replace(hour=20),
        )
    elif case == "missing_identity":
        rules = [replace(binding(), identities=None)]
    result = collect_with_fetcher(
        NoConfigReads(), rules, slot_at=slot, fetcher_factory=forbidden, clock=forbidden
    )
    assert result.fetcher_call_count == result.collection.fetch_call_count == 0


def test_real_strict_method_is_used_once_with_only_planned_cninfo_security(monkeypatch):
    # Exercise the REAL strict method; replace only its external provider leaf.
    fetcher = AnnouncementFetcher.__new__(AnnouncementFetcher)
    calls = []

    def provider(code, start, end, **options):
        calls.append((code, start, end, options))
        return [row()]

    monkeypatch.setattr(fetcher, "_fetch_cninfo_status_window", provider)
    result = run(fetcher, binding(), config=NoConfigReads())
    assert len(calls) == result.fetcher_call_count == 1
    assert calls[0][:3] == ("000958", date(2026, 12, 9), date(2026, 12, 10))
    assert result.fetcher_calls[0].codes == ("000958",)
    (document,) = result.collection.documents
    assert document.published_at is None and document.time_precision == "date"
    assert document.coverage == "complete" and document.matched_rule_refs == ("r1",)
    assert json.loads(document.raw_json)["raw_source_time"]["published_at"].endswith(
        "+08:00"
    )
    json.dumps(result.to_dict(), allow_nan=False)


@pytest.mark.parametrize(
    "source,changes,precision,offset",
    [
        ("hkex", {"published_at": "2026-12-10 18:22:00"}, "second", 8),
        ("hkex", {"published_at": "2026-12-10 18:22"}, "minute", 8),
        ("cninfo", {"published_at": "2026-12-10T00:00:00+08:00"}, "date", None),
        ("sse", {"published_at": "2026-12-10 00:00:00"}, "date", None),
        (
            "sec",
            {"date": "2026-12-09", "published_at": None, "reportDate": "2026-09-30"},
            "date",
            None,
        ),
        (
            "sec",
            {"date": "2026-12-09", "published_at": "2026-12-09T00:00:00Z"},
            "date",
            None,
        ),
        ("sgx", {"published_at": "2026-12-10T18:22:00+08:00"}, "second", 8),
        ("sgx", {"published_at": "2026-12-10T18:22:00.123+08:00"}, "microsecond", 8),
        (
            "sec",
            {
                "date": "2026-12-09",
                "published_at": None,
                "acceptanceDateTime": "2026-12-09T18:00:00Z",
            },
            "second",
            0,
        ),
    ],
)
def test_source_time_normalization_preserves_precision_and_raw_input(
    source, changes, precision, offset
):
    original = row(**changes)
    snapshot = deepcopy(original)
    result = normalize_source_time(original, source, NOW)
    assert result["time_precision"] == precision and original == snapshot
    assert result["raw_source_time"]["published_at"] == original["published_at"]
    if offset is None:
        assert result["published_at"] is None
    else:
        assert datetime.fromisoformat(result["published_at"]).utcoffset() == timedelta(
            hours=offset
        )


def test_fetch_observation_and_sec_report_date_never_become_publication_time():
    with pytest.raises(ValueError, match="publication_date_unresolved"):
        normalize_source_time(
            {"reportDate": "2026-09-30", "observed_at": NOW}, "sec", NOW
        )
    normalized = normalize_source_time(
        {"filingDate": "2026-12-09", "reportDate": "2026-09-30", "observed_at": NOW},
        "sec",
        NOW,
    )
    assert normalized["publication_date"] == "2026-12-09"
    assert normalized["published_at"] is None and normalized["time_precision"] == "date"


@pytest.mark.parametrize(
    "source,changes",
    [
        ("hkex", {"published_at": "bad"}),
        ("hkex", {"published_at": "2026-12-10 19:00:01"}),
        ("hkex", {"date": "2026-12-11", "published_at": None}),
        ("sgx", {"published_at": "2026-12-10 18:22:00"}),
        ("sec", {"date": None, "published_at": None, "reportDate": "2026-09-30"}),
        ("cninfo", {"date": "bad"}),
        ("cninfo", {"published_at": "2026-12-11T00:00:00+08:00"}),
        ("cninfo", {"published_at": 123}),
    ],
)
def test_invalid_future_or_unresolved_source_times_are_rejected(source, changes):
    with pytest.raises((ValueError, TypeError)):
        normalize_source_time(row(**changes), source, NOW)


@pytest.mark.parametrize(
    "changes",
    [
        {"coverage_start": date(2026, 12, 10)},
        {"coverage_end": date(2026, 12, 8)},
        {"coverage_start": None},
        {"error": "timeout"},
        {"available": "yes"},
        {"pagination_complete": False},
        {"pagination_complete": "false"},
        {"complete": None},
        {"coverage_status": "complete_empty"},
        {"truncated": True},
        {"has_more": True},
        {"pagination": {"hasMore": True}},
        {"diagnostics": {"limit_reached": True}},
        {"next_cursor": "page2"},
        {"coverage_status": "incomplete"},
        {"status": "broken"},
    ],
)
def test_available_true_never_overrides_incomplete_coverage(changes):
    result = run(FakeFetcher({"000958": status([row()], **changes)}), binding())
    assert result.collection.coverage[0].status in {"incomplete", "unavailable"}
    assert result.collection.matches[0].result.matched


def test_original_status_fields_remain_and_partial_valid_rows_still_match():
    raw = status([row()], available=False, error="partial pages timeout")
    query = plan_announcement_dependencies({}, [binding()], slot_at=NOW).queries
    adapter = make_fetch(FakeFetcher({"000958": raw}), queries=query, observed_at=NOW)
    normalized = adapter(["000958"], date(2026, 12, 9), date(2026, 12, 10))["000958"]
    for key in ("available", "coverage_start", "coverage_end", "source", "error"):
        assert normalized[key] == raw[key]
    assert normalized["coverage_status"] == "unavailable" and normalized["items"]
    result = run(FakeFetcher({"000958": raw}), binding())
    assert result.collection.matches[0].result.matched
    assert result.collection.documents[0].error == "partial pages timeout"


def test_bad_rows_and_source_conflicts_are_quarantined_without_losing_valid_match():
    rows = [
        row(),
        row(published_at="bad"),
        row(exchange="hkex"),
        row(stock_code="601088"),
        row(source="sec"),
        None,
    ]
    raw = status(rows)
    before = deepcopy(raw)
    result = run(FakeFetcher({"000958": raw}), binding())
    assert raw == before
    assert (
        len(result.collection.documents) == 1
        and result.collection.matches[0].result.matched
    )
    assert result.collection.coverage[0].status == "incomplete"
    errors = [
        d for d in result.collection.diagnostics if d.code == "adapter_row_quarantined"
    ]
    assert len(errors) == 5 and all(d.row_index is not None for d in errors)
    metadata = json.loads(result.collection.coverage[0].metadata_json)
    assert len(metadata["adapter_quarantine"]) == 5 and metadata["adapter_raw_status"]


def test_status_source_conflict_does_not_get_rewritten_to_expected_source():
    result = run(FakeFetcher({"000958": status([row()], source="sec")}), binding())
    assert not result.collection.documents
    assert any(
        d.code == "status_source_conflict" for d in result.collection.diagnostics
    )
    metadata = json.loads(result.collection.coverage[0].metadata_json)
    assert metadata["source"] == "sec"


def test_legacy_route_conflict_never_calls_fetcher():
    misleading = {"000958": {"market": "A", "security_type": "fund", "exchange": "SSE"}}
    fetcher = FakeFetcher({})
    result = run(fetcher, binding(records=misleading))
    assert result.fetcher_call_count == len(fetcher.calls) == 0
    assert any(
        d.code == "fetcher_route_conflict" for d in result.collection.diagnostics
    )


def test_real_pnb_metadata_still_matches_approved_alias_through_adapter():
    path = Path(__file__).parents[1] / "fixtures/announcements/000958/metadata.json"
    metadata = json.loads(path.read_text("utf-8"))
    assert metadata["synthetic"] is False
    items = metadata["announcements"]
    value = binding(keywords=[], topics=["asset_injection"], synonyms_version=VERSION)
    result = run(FakeFetcher({"000958": status(items)}), value)
    purpose = {r["announcement_id"]: r["purpose"] for r in items}
    matches = result.collection.matches
    assert {purpose[m.document_id] for m in matches if m.result.matched} == {"P", "B"}
    b = next(m for m in matches if purpose[m.document_id] == "B")
    assert b.result.matched_alias_ids == ("asset_injection.share_purchase",)
    assert any(h.code == "unlock_follow_up" for h in b.result.stage_hints)


def test_source_grouping_and_sgx_response_aliases_are_auditable():
    source_by_code = {
        "000958": "cninfo",
        "601088": "cninfo",
        "510880": "sse",
        "00700": "hkex",
        "D05.SI": "sgx",
        "AAPL": "sec",
    }

    def response(codes, start, end):
        return {
            code.replace(".", "-"): status(
                [], source=source_by_code[code], start=start, end=end
            )
            for code in codes
        }

    fetcher = FakeFetcher(response)
    value = binding(list(source_by_code))
    result = run(fetcher, value, binding(ref="shared"))
    assert result.fetcher_call_count == result.collection.fetch_call_count == 5
    assert next(c.codes for c in result.fetcher_calls if c.source == "cninfo") == (
        "000958",
        "601088",
    )
    assert all(c.status == "complete_empty" for c in result.collection.coverage)


def test_direct_adapter_rejects_unplanned_or_mixed_source_calls_before_fetch():
    value = binding(["000958", "00700"])
    queries = plan_announcement_dependencies({}, [value], slot_at=NOW).queries
    fetcher = FakeFetcher({})
    adapter = make_fetch(fetcher, queries=queries, observed_at=NOW)
    for codes in (["AAPL"], ["000958", "00700"]):
        with pytest.raises(ValueError):
            adapter(codes, date(2026, 12, 9), date(2026, 12, 10))
    assert adapter([], date(2026, 12, 9), date(2026, 12, 10)) == {}
    assert not fetcher.calls


@pytest.mark.parametrize("response", [None, [], {}, {"000958": []}])
def test_bad_fetch_status_is_unavailable_not_complete_empty(response):
    result = run(FakeFetcher(response), binding())
    assert result.collection.coverage[0].status == "unavailable"
    assert result.collection.diagnostics and not result.collection.documents


def test_unverified_cninfo_milliseconds_do_not_claim_exact_time():
    raw = row(published_at="2026-12-10T10:22:00+08:00", publication_date=None)
    result = normalize_source_time(raw, "cninfo", NOW)
    assert result["publication_date"] == "2026-12-10"
    assert result["published_at"] is None and result["time_precision"] == "date"
    verified = normalize_source_time({**raw, "time_precision": "second"}, "cninfo", NOW)
    assert verified["published_at"] == raw["published_at"]


@pytest.mark.parametrize(
    "code,source,published,day",
    [
        ("00700", "hkex", "2026-12-10 18:22:00", "2026-12-10"),
        ("510880", "sse", "2026-12-10 00:00:00", "2026-12-10"),
        ("D05.SI", "sgx", "2026-12-10T18:22:00+08:00", "2026-12-10"),
        ("AAPL", "sec", None, "2026-12-09"),
    ],
)
def test_normalized_source_times_survive_s2_collection(code, source, published, day):
    item = row(stock_code=code, exchange=source, date=day, published_at=published)
    fetcher = FakeFetcher(
        lambda codes, start, end: {
            code: status([item], source=source, start=start, end=end)
        }
    )
    result = run(fetcher, binding([code]))
    (document,) = result.collection.documents
    assert (
        document.source == source
        and document.publication_date == date.fromisoformat(day)
    )
    if source in {"sse", "sec"}:
        assert document.published_at is None and document.time_precision == "date"
    else:
        assert document.published_at.utcoffset() == timedelta(hours=8)
        assert document.time_precision == "second"


def test_fetcher_exception_is_counted_once_and_other_source_continues():
    def response(codes, start, end):
        if codes == ["000958"]:
            raise TimeoutError("synthetic")
        return {"510880": status([], source="sse", start=start, end=end)}

    fetcher = FakeFetcher(response)
    result = run(fetcher, binding(["000958", "510880"]))
    assert result.fetcher_call_count == len(fetcher.calls) == 2
    assert [c.status for c in result.collection.coverage] == [
        "unavailable",
        "complete_empty",
    ]


def test_foreign_only_weekend_plan_does_not_construct_fetcher():
    result = collect_with_fetcher(
        NoConfigReads(),
        [binding(["00700"])],
        slot_at=datetime.fromisoformat("2026-12-12T10:00:00+08:00"),
        fetcher_factory=lambda: pytest.fail("foreign weekend fetcher constructed"),
    )
    assert result.fetcher_call_count == 0
