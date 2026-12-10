"""Injected S2 replay. Real P/N/B titles; all envelopes/identities are synthetic."""

import json
import sqlite3
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import pytest
import requests

from src.triggers.announcement_collection import collect_announcements, source_window
from src.triggers.announcement_dependencies import AnnouncementRuleBinding
from src.triggers.announcement_identity import (
    confirm_rule_identities,
    preview_rule_identities,
)
from src.triggers.announcement_keywords import NORMALIZATION_VERSION, load_catalog
from src.triggers.announcement_rule_schema import normalize_announcement_rule

SLOT = datetime.fromisoformat("2026-12-10T09:50:00+08:00")
VERSION = "asset-topics-2026-12-10-v2"
RECORDS = {
    "000958": {"market": "A", "security_type": "company", "exchange": "SZSE"},
    "601088": {"market": "A", "security_type": "company", "exchange": "SSE"},
    "510880": {"market": "A", "security_type": "fund", "exchange": "SSE"},
    "00700": {"market": "HK", "security_type": "company", "exchange": "HKEX"},
    "D05.SI": {"market": "SGX", "security_type": "company", "exchange": "SGX"},
    "AAPL": {"market": "US", "security_type": "company", "exchange": "NASDAQ"},
}
FIVE = ["000958", "510880", "00700", "D05.SI", "AAPL"]


@pytest.fixture(autouse=True)
def forbid_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("S2 must only use injected fetch, never network/DB/providers")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    from src.data.announcement_fetcher import AnnouncementFetcher

    monkeypatch.setattr(AnnouncementFetcher, "__init__", forbidden)


class NoConfigReads(dict):
    def get(self, *args, **kwargs):
        pytest.fail("empty/explicit scope must not read config pool")


def binding(symbols=("000958",), *, ref="r1", config=None, confirmed=True, **event):
    value = {
        "kind": "announcement.classified",
        "policy_version": "announcement_v1",
        "selection": "keyword",
        "keywords": ["资产注入"],
        "synonyms_version": "literal-only",
        "normalization_version": NORMALIZATION_VERSION,
        **event,
    }
    if symbols is not None:
        value["symbols"] = list(symbols)
    spec = normalize_announcement_rule(
        {"event": value},
        catalog=load_catalog(VERSION) if value["synonyms_version"] == VERSION else None,
    )
    preview = preview_rule_identities(
        spec, config or {}, observed_at=SLOT, records=RECORDS
    )
    scope = (
        confirm_rule_identities(
            preview,
            accepted=True,
            expected_preview_hash=preview.sha256,
            confirmed_by="synthetic-user",
            confirmed_at=SLOT,
        )
        if confirmed
        else preview
    )
    return AnnouncementRuleBinding(ref, spec, scope)


def status(items, start=date(2026, 12, 9), end=date(2026, 12, 10), **changes):
    return {
        "available": True,
        "items": items,
        "error": None,
        "coverage_status": "complete",
        "coverage_start": start,
        "coverage_end": end,
        **changes,
    }


def row(**changes):
    return {
        "symbol": "000958",
        "title": "资产注入公告",
        "date": "2026-12-10",
        "url": "https://example.test/document.pdf",
        "document_id": "synthetic-1",
        **changes,
    }


def run(*rules, fetch=None, config=None, slot=SLOT, **kwargs):
    return collect_announcements(
        {} if config is None else config, rules, slot_at=slot, fetch=fetch, **kwargs
    )


@pytest.mark.parametrize(
    "case", ["none", "price", "date", "q3", "paused", "finished", "non_slot"]
)
def test_zero_calls_and_no_config_or_clock_read(case):
    def forbidden(*args):
        pytest.fail("unexpected fetch or clock")

    rules, slot = [], SLOT
    if case in {"price", "date", "q3"}:
        spec = {
            "price": {"condition": {}},
            "date": {"schedule": {}},
            "q3": {"event": {"kind": "announcement.q3_report"}},
        }[case]
        rules = [AnnouncementRuleBinding("old", spec)]
    elif case in {"paused", "finished"}:
        rules = [replace(binding(None, config={"stocks": FIVE}), state=case)]
    elif case == "non_slot":
        rules = [binding(None, config={"stocks": FIVE})]
        slot = SLOT.replace(hour=10, minute=0)
    result = run(
        *rules, config=NoConfigReads(), fetch=forbidden, clock=forbidden, slot=slot
    )
    assert result.fetch_call_count == 0 and not result.documents and not result.sources


def test_single_cninfo_call_contract_and_serialization():
    calls = []

    def fetch(codes, start, end):
        calls.append((codes, start, end))
        return {"000958": status([row()])}

    result = run(binding(), fetch=fetch, config=NoConfigReads())
    assert calls == [(["000958"], date(2026, 12, 9), date(2026, 12, 10))]
    assert result.fetch_call_count == 1 and result.sources == ("cninfo",)
    (document,) = result.documents
    assert document.first_seen == SLOT and document.published_at is None
    assert document.time_precision == "date" and document.coverage == "complete"
    assert document.matched_rule_refs == ("r1",)
    assert document.identity_hashes
    assert result.per_rule_matches["r1"][0].result.matched
    output = result.to_dict()
    assert output["fetch_call_count"] == 1
    assert output["documents"][0]["first_seen"] == SLOT.isoformat()
    assert output["queries"][0]["query_scope"]["symbol"] == "000958"
    json.dumps(output, allow_nan=False)


def test_sources_grouping_shared_references_and_source_local_dates():
    calls = []

    def factory(source):
        def fetch(codes, start, end):
            calls.append((source, codes, start, end))
            return {code: status([], start, end, source=source) for code in codes}

        return fetch

    callbacks = {
        source: factory(source) for source in ("cninfo", "sse", "hkex", "sgx", "sec")
    }
    result = run(binding(FIVE + ["601088"]), binding(ref="shared"), fetch=callbacks)
    assert result.fetch_call_count == 5 and len(result.queries) == 6
    assert next(c[1] for c in calls if c[0] == "cninfo") == ["000958", "601088"]
    assert next(c[2:] for c in calls if c[0] == "sec") == (
        date(2026, 12, 8),
        date(2026, 12, 9),
    )
    assert all(
        c[2:] == (date(2026, 12, 9), date(2026, 12, 10)) for c in calls if c[0] != "sec"
    )
    assert all(c.status == "complete_empty" for c in result.coverage)
    calls.clear()
    weekend = run(
        binding(FIVE),
        fetch=callbacks,
        slot=datetime.fromisoformat("2026-12-12T10:00:00+08:00"),
    )
    assert weekend.fetch_call_count == 2 and weekend.sources == ("cninfo", "sse")


def test_pool_expansion_only_collects_confirmed_members():
    config = {"stocks": ["000958", "510880"]}
    pool = binding(None, config=config)
    config["stocks"].append("00700")
    calls = []

    def fetch(codes, start, end):
        calls.append(codes)
        return {code: status([], start, end) for code in codes}

    result = run(pool, binding(ref="shared"), config=config, fetch=fetch)
    assert calls == [["000958"], ["510880"]]
    assert any(
        d.code == "identity_confirmation_required" and d.symbol == "00700"
        for d in result.diagnostics
    )


@pytest.mark.parametrize("case", ["inferred", "missing", "edited"])
def test_unconfirmed_or_changed_rule_never_fetches(case):
    value = binding(confirmed=False) if case == "inferred" else binding()
    if case == "missing":
        value = replace(value, identities=None)
    if case == "edited":
        value = replace(value, spec=binding(keywords=["分红"]).spec)
    result = run(value, fetch=lambda *args: pytest.fail("unconfirmed fetch"))
    assert result.fetch_call_count == 0
    assert any(d.code == "identity_confirmation_required" for d in result.diagnostics)


def test_real_pnb_metadata_matches_frozen_aliases_and_preserves_stages():
    path = Path(__file__).parents[1] / "fixtures/announcements/000958/metadata.json"
    metadata = json.loads(path.read_text("utf-8"))
    assert metadata["synthetic"] is False
    items = metadata["announcements"]
    topic = binding(
        ref="topic", topics=["asset_injection"], keywords=[], synonyms_version=VERSION
    )
    result = run(
        topic, binding(ref="literal"), fetch=lambda *args: {"000958": status(items)}
    )
    purposes = {r["announcement_id"]: r["purpose"] for r in items}
    matched = {
        purposes[m.document_id]
        for m in result.per_rule_matches["topic"]
        if m.result.matched
    }
    assert matched == {"P", "B"}
    assert not any(m.result.matched for m in result.per_rule_matches["literal"])
    b = next(
        m
        for m in result.matches
        if m.rule_ref == "topic" and purposes[m.document_id] == "B"
    )
    assert b.result.matched_alias_ids == ("asset_injection.share_purchase",)
    assert any(h.code == "unlock_follow_up" for h in b.result.stage_hints)
    assert all(e.raw_fragment in b.result.raw_text for e in b.result.evidence)
    assert all(
        d.published_at is None and d.time_precision == "date" for d in result.documents
    )
    # These historic real titles are matching evidence, not eligible new events.
    assert any(d.code == "document_outside_query_window" for d in result.diagnostics)


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({"available": False, "error": "timeout"}, "unavailable"),
        ({"available": "yes"}, "incomplete"),
        ({"status": "broken"}, "incomplete"),
        ({"status": []}, "incomplete"),
        ({"coverage_status": {}}, "incomplete"),
        ({"coverage_status": "incomplete"}, "incomplete"),
        ({"coverage_status": "unavailable"}, "unavailable"),
        ({"coverage_status": "complete_empty"}, "incomplete"),
        ({"pagination_complete": False}, "incomplete"),
        ({"coverage_start": None}, "incomplete"),
    ],
)
def test_partial_or_bad_status_keeps_valid_documents(changes, expected):
    result = run(binding(), fetch=lambda *args: {"000958": status([row()], **changes)})
    assert result.coverage[0].status == expected and result.diagnostics
    assert result.documents[0].coverage == expected
    assert result.matches[0].result.matched


@pytest.mark.parametrize(
    "bad",
    [None, [], {"available": True, "items": {}}, {"available": False, "items": []}],
)
def test_failures_never_become_complete_empty(bad):
    result = run(binding(), fetch=lambda *args: {"000958": bad})
    assert result.coverage[0].status != "complete_empty"
    assert result.diagnostics and not result.documents


def test_missing_fetch_and_source_exception_do_not_retry_or_abort_other_sources():
    missing = run(binding())
    assert missing.fetch_call_count == 0
    assert any(d.code == "fetch_not_configured" for d in missing.diagnostics)

    def broken(*args):
        raise TimeoutError("synthetic timeout")

    result = run(
        binding(["000958", "510880"]),
        fetch={
            "cninfo": broken,
            "sse": lambda codes, start, end: {"510880": status([], start, end)},
        },
    )
    assert result.fetch_call_count == 2
    assert [c.status for c in result.coverage] == ["unavailable", "complete_empty"]


def test_bad_rows_are_isolated_with_row_hash_and_valid_rows_match():
    items = [
        None,
        row(symbol="00700"),
        row(exchange="sec"),
        row(title=None),
        row(date="bad"),
        row(published_at="2026-12-10T09:00:00"),
        row(primaryDocDescription=123),
        row(),
    ]
    result = run(binding(), fetch=lambda *args: {"000958": status(items)})
    assert len(result.documents) == len(result.matches) == 1
    assert result.matches[0].result.matched
    assert result.coverage[0].items_invalid == 7
    errors = [d for d in result.diagnostics if d.code == "invalid_document"]
    assert len(errors) == 7 and all(
        d.row_hash and d.row_index is not None for d in errors
    )


def test_response_identity_and_source_must_match_plan():
    result = run(
        binding(),
        fetch=lambda *args: {
            "000958": status([row()], source="sec"),
            "00700": status([row(symbol="00700")]),
        },
    )
    assert not result.documents
    assert {d.code for d in result.diagnostics} >= {
        "status_source_conflict",
        "unrequested_response_symbol",
    }
    result = run(
        binding(["D05.SI"]),
        fetch=lambda *args: {"D05.SI": status([]), "D05-SI": status([])},
    )
    assert not result.documents and result.coverage[0].status == "unavailable"


def test_url_fingerprint_dedup_revision_and_timestamp_precision():
    item = row(
        published_at="2026-12-10T09:30:01.123456+08:00", time_precision="microsecond"
    )
    del item["document_id"]
    result = run(binding(), fetch=lambda *args: {"000958": status([item, item])})
    (document,) = result.documents
    assert document.id_basis == "url_fingerprint" and document.document_id.startswith(
        "url-sha256:"
    )
    assert document.published_at.microsecond == 123456
    assert document.time_precision == "microsecond"
    assert any(d.code == "duplicate_document" for d in result.diagnostics)
    changed = {**item, "title": "更正资产注入公告"}
    revised = run(binding(), fetch=lambda *args: {"000958": status([item, changed])})
    assert len(revised.documents) == 2
    assert revised.documents[0].document_id == revised.documents[1].document_id
    assert revised.coverage[0].status == "incomplete"


def test_sgx_substantive_title_and_us_explicit_description_use_p1a_contract():
    sgx = binding(["D05.SI"], ref="sg", keywords=["Business Updates"])
    us = binding(
        ["AAPL"],
        ref="us",
        keywords=["asset purchase"],
        keyword_fields=["primaryDocDescription"],
    )
    form = binding(["AAPL"], ref="form", keywords=["asset purchase"])

    def fetch(codes, start, end):
        if codes == ["D05.SI"]:
            item = row(
                symbol="D05.SI",
                title="General Announcement::Business Updates",
                type="General Announcement",
            )
        else:
            item = row(
                symbol="AAPL",
                title="8-K · 重大事件报告",
                form="8-K",
                primaryDocDescription="Asset purchase announcement",
            )
        return {codes[0]: status([item], start, end)}

    result = run(sgx, us, form, fetch=fetch)
    assert result.per_rule_matches["sg"][0].result.matched
    assert result.per_rule_matches["us"][0].result.matched
    assert not result.per_rule_matches["form"][0].result.field_available


def test_clock_read_once_first_seen_stays_slot_and_dst_window_union():
    ticks = []
    now = datetime.fromisoformat("2026-12-11T01:00:00+08:00")

    def clock():
        ticks.append(1)
        return now

    result = run(
        binding(),
        clock=clock,
        fetch=lambda codes, start, end: {codes[0]: status([row()], start, end)},
    )
    assert ticks == [1] and result.documents[0].first_seen == SLOT
    assert result.fetch_calls[0].end == date(2026, 12, 11)
    # After a 23-hour spring-forward day, absolute 24h reaches D-2 locally.
    assert source_window(
        "sec", datetime.fromisoformat("2026-03-09T00:30:00-04:00")
    ) == (date(2026, 3, 7), date(2026, 3, 9))
    with pytest.raises(ValueError, match="aware_collection_timestamp_required"):
        run(binding(), clock=lambda: datetime(2026, 12, 10))  # noqa: DTZ001 - rejection


def test_every_referencing_rule_has_a_result_even_when_field_is_unavailable():
    value = binding(keyword_fields=["primaryDocDescription"])
    # Legacy input with the same label cannot overwrite the validated binding.
    legacy = AnnouncementRuleBinding("r1", {"condition": {}})
    result = run(value, legacy, fetch=lambda *args: {"000958": status([row()])})
    (match,) = result.per_rule_matches["r1"]
    assert not match.result.field_available and not match.result.matched
    assert result.documents[0].matched_rule_refs == ()
    assert any(
        d.rule_ref == "r1" and d.code == "keyword_field_unavailable"
        for d in result.diagnostics
    )


@pytest.mark.parametrize("response", [[], None, {}, {"not requested": status([])}])
def test_invalid_or_missing_response_never_means_empty_success(response):
    result = run(binding(), fetch=lambda *args: response)
    assert result.fetch_call_count == 1 and result.diagnostics
    assert result.coverage[0].status == "unavailable"


def test_available_without_explicit_coverage_is_not_complete_empty():
    result = run(
        binding(), fetch=lambda *args: {"000958": {"available": True, "items": []}}
    )
    assert result.coverage[0].status == "incomplete"
