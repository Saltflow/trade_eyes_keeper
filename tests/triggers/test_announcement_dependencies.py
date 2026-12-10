"""Pure S1 planner; synthetic confirmed identities, never live queries."""

import sqlite3
from dataclasses import replace
from datetime import datetime

import pytest
import requests

from src.triggers.announcement_dependencies import (
    AnnouncementRuleBinding,
    plan_announcement_dependencies,
)
from src.triggers.announcement_identity import (
    confirm_rule_identities,
    preview_rule_identities,
)
from src.triggers.announcement_keywords import NORMALIZATION_VERSION, load_catalog
from src.triggers.announcement_rule_schema import normalize_announcement_rule

NOW = "2026-12-10T09:00:00+08:00"
SLOT = datetime.fromisoformat("2026-12-10T09:50:00+08:00")
IDENTITIES = {
    "000958": {"market": "A", "security_type": "company", "exchange": "SZSE"},
    "510880": {"market": "A", "security_type": "fund", "exchange": "SSE"},
    "508091": {"market": "A", "security_type": "reit", "exchange": "SSE"},
    "00700": {"market": "HK", "security_type": "company", "exchange": "HKEX"},
    "D05.SI": {"market": "SGX", "security_type": "company", "exchange": "SGX"},
    "AAPL": {"market": "US", "security_type": "company", "exchange": "NASDAQ"},
}
FIVE = ["000958", "510880", "00700", "D05.SI", "AAPL"]


@pytest.fixture(autouse=True)
def forbid_io_and_inference(monkeypatch):
    from src.instruments import classifier

    def forbidden(*args, **kwargs):
        pytest.fail("planner and explicit identity fixtures must not infer or use IO")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(classifier, "detect_market", forbidden)
    monkeypatch.setattr(classifier, "classify_instrument", forbidden)


class UnreadableConfig(dict):
    def get(self, *args, **kwargs):
        pytest.fail("config must not be read for absent/explicit rules")


def binding(
    symbols=("000958",),
    *,
    ref="owner/rule/1",
    config=None,
    confirmed=True,
    records=None,
    state="active",
    **event,
):
    values = {
        "kind": "announcement.classified",
        "policy_version": "announcement_v1",
        "selection": "keyword",
        "keywords": ["资产注入"],
        "synonyms_version": "literal-only",
        "normalization_version": NORMALIZATION_VERSION,
        **event,
    }
    if symbols is not None:
        values["symbols"] = list(symbols)
    version = values["synonyms_version"]
    spec = normalize_announcement_rule(
        {"event": values},
        catalog=load_catalog(version) if version != "literal-only" else None,
    )
    preview = preview_rule_identities(
        spec,
        config or {},
        observed_at=NOW,
        records=IDENTITIES if records is None else records,
    )
    scope = (
        confirm_rule_identities(
            preview,
            expected_preview_hash=preview.sha256,
            accepted=True,
            confirmed_by="synthetic-user",
            confirmed_at=NOW,
        )
        if confirmed
        else preview
    )
    return AnnouncementRuleBinding(ref, spec, scope, state)


def plan(*rules, config=None, slot=SLOT, markets=None):
    return plan_announcement_dependencies(
        {} if config is None else config, rules, slot_at=slot, markets=markets
    )


def test_no_rules_or_only_legacy_rules_do_not_read_pool_or_create_sources():
    assert plan(config=UnreadableConfig()).queries == ()
    old = [
        AnnouncementRuleBinding(str(i), spec)
        for i, spec in enumerate(
            [
                {"condition": {"field": "quotes.000958.last", "op": "lt", "value": 10}},
                {"schedule": {"kind": "daily", "at": "19:00"}},
                {"event": {"kind": "announcement.q3_report"}},
                {"event": {"kind": "dividend.next_payment"}},
            ]
        )
    ]
    result = plan(*old, config=UnreadableConfig())
    assert result.queries == result.sources == result.diagnostics == ()


def test_single_confirmed_company_is_only_cninfo_without_reading_pool():
    result = plan(binding(), config=UnreadableConfig())
    assert result.sources == ("cninfo",)
    (query,) = result.queries
    assert query.canonical_symbol == "000958" and query.security_type == "company"
    assert query.query_scope == {"kind": "security", "symbol": "000958"}
    assert query.rule_refs == ("owner/rule/1",)
    assert query.to_dict()["source"] == "cninfo"


def test_missing_or_inferred_identity_never_queries():
    raw = binding(confirmed=False)
    for value in (raw, replace(raw, identities=None)):
        result = plan(value, config=UnreadableConfig())
        assert not result.queries
        assert result.diagnostics[0].code == "identity_confirmation_required"
    assert plan(binding()).queries


def test_five_markets_union_dedup_and_shared_rule_refs():
    a = binding(FIVE + ["000958"], ref="r1")
    b = binding(["000958", "00700"], ref="r2")
    result = plan(a, b, a, config=UnreadableConfig())
    assert len(result.queries) == 5
    assert result.sources == ("cninfo", "hkex", "sec", "sgx", "sse")
    shared = next(q for q in result.queries if q.canonical_symbol == "000958")
    assert shared.rule_refs == ("r1", "r2")
    assert plan(b, a, config=UnreadableConfig()) == result


@pytest.mark.parametrize(
    "slot",
    [
        "2026-12-12T10:00:00+08:00",
        "2026-12-12T14:00:00+08:00",
        "2026-12-13T19:00:00+08:00",
        "2026-12-12T02:00:00+00:00",
    ],
)
def test_weekend_slots_are_mainland_company_fund_reit_only(slot):
    result = plan(binding(FIVE + ["508091"]), slot=datetime.fromisoformat(slot))
    assert {q.canonical_symbol for q in result.queries} == {
        "000958",
        "510880",
        "508091",
    }
    assert result.sources == ("cninfo", "sse")


@pytest.mark.parametrize(
    "slot",
    [
        "2026-12-12T09:50:00+08:00",
        "2026-12-10T10:00:00+08:00",
        "2026-12-10T23:00:00+08:00",
        "2026-12-10T09:50:01+08:00",
    ],
)
def test_noncollection_slots_do_not_read_pool(slot):
    result = plan(
        binding(None, config={"stocks": FIVE}),
        config=UnreadableConfig(),
        slot=datetime.fromisoformat(slot),
    )
    assert not result.queries
    assert result.diagnostics[0].code == "not_announcement_collection_slot"


def test_market_filter_and_weekend_cannot_be_overridden():
    assert plan(binding(FIVE), markets=["HK"]).sources == ("hkex",)
    assert not plan(binding(FIVE), markets=[]).queries
    assert not plan(
        binding(FIVE),
        markets=["HK"],
        slot=datetime.fromisoformat("2026-12-12T10:00:00+08:00"),
    ).queries
    with pytest.raises(ValueError, match="unsupported_market_filter"):
        plan(binding(), markets=["Mars"])
    with pytest.raises(ValueError, match="aware_slot_timestamp_required"):
        plan(binding(), slot=datetime(2026, 12, 10, 9, 50))  # noqa: DTZ001 - rejection test


@pytest.mark.parametrize(
    "state", ["paused", "deleted", "finished", "completed", "ended"]
)
def test_inactive_rules_do_not_read_pool_or_contribute_refs(state):
    inactive = binding(None, config={"stocks": FIVE}, state=state)
    assert not plan(inactive, config=UnreadableConfig()).queries
    result = plan(inactive, binding(ref="active"), config=UnreadableConfig())
    assert result.queries[0].rule_refs == ("active",)


def test_dynamic_pool_new_members_need_rule_specific_confirmation():
    pool = binding(None, config={"stocks": ["000958"]}, ref="pool")
    config = {"stocks": ["000958", "00700", "000958"]}
    result = plan(pool, config=config)
    assert [q.canonical_symbol for q in result.queries] == ["000958"]
    assert any(
        d.symbol == "00700" and d.code == "identity_confirmation_required"
        for d in result.diagnostics
    )
    # Another rule's confirmation doesn't grant the pool rule authority.
    shared = plan(pool, binding(["00700"], ref="single"), config=config)
    assert next(
        q for q in shared.queries if q.canonical_symbol == "00700"
    ).rule_refs == ("single",)
    refreshed = binding(None, config=config, ref="pool")
    assert len(plan(refreshed, config=config).queries) == 2
    assert not plan(pool, config={"stocks": []}).queries  # Removed members stop.


def test_empty_pool_snapshot_never_confirms_future_members():
    pool = binding(None, config={"stocks": []})
    result = plan(pool, config={"stocks": ["000958"]})
    assert not result.queries
    assert result.diagnostics[0].code == "identity_confirmation_required"


def test_full_pool_and_explicit_rules_share_only_confirmed_queries():
    config = {"stocks": FIVE}
    pool = binding(None, config=config, ref="pool")
    explicit = binding(ref="explicit")
    result = plan(pool, explicit, config=config)
    assert len(result.queries) == 5
    query = next(q for q in result.queries if q.canonical_symbol == "000958")
    assert query.rule_refs == ("explicit", "pool")
    # A weekday public holiday still uses the weekday slot contract.
    holiday = datetime.fromisoformat("2026-10-01T09:50:00+08:00")
    assert len(plan(pool, config=config, slot=holiday).queries) == 5


def test_changed_spec_and_tampered_snapshot_are_not_used():
    original = binding()
    different = binding(keywords=["分红"])
    result = plan(replace(different, identities=original.identities))
    assert not result.queries and result.diagnostics[0].detail == "rule_changed"
    tampered = replace(original.identities, sha256="bad")
    result = plan(replace(original, identities=tampered))
    assert not result.queries and result.diagnostics[0].code == "identity_unresolved"


def test_conflicting_confirmed_identities_block_all_refs_for_that_symbol():
    company = binding(ref="company")
    records = {"000958": {**IDENTITIES["000958"], "security_type": "fund"}}
    fund = binding(ref="fund", records=records)
    result = plan(company, fund)
    assert not result.queries
    assert {d.rule_ref for d in result.diagnostics} == {"company", "fund"}
    assert all(d.code == "identity_unresolved" for d in result.diagnostics)


def test_unresolved_preview_and_conflicting_rule_refs_are_diagnostic():
    unresolved = binding(confirmed=False, records={"000958": {"market": "unknown"}})
    result = plan(unresolved)
    assert not result.queries
    assert {d.code for d in result.diagnostics} == {
        "identity_confirmation_required",
        "identity_unresolved",
    }
    result = plan(binding(ref="same"), binding(["00700"], ref="same"))
    assert not result.queries and result.diagnostics[0].detail == "conflicting_rule_ref"


def test_non_mainland_alias_scope_and_us_description_gap_are_visible():
    selected = binding(
        ["00700", "AAPL"],
        keywords=[],
        topics=["asset_injection"],
        synonyms_version="asset-topics-2026-12-10-v2",
    )
    result = plan(selected)
    assert len(result.queries) == 2  # Planning is not a claim that matching succeeded.
    assert {
        d.symbol for d in result.diagnostics if d.code == "alias_not_applicable"
    } == {"00700", "AAPL"}
    assert any(
        d.code == "keyword_field_unavailable" and d.symbol == "AAPL"
        for d in result.diagnostics
    )
    result = plan(binding(["AAPL"], keyword_fields=["primaryDocDescription"]))
    assert any(d.code == "keyword_field_conditional" for d in result.diagnostics)


def test_unvalidated_new_rules_are_rejected_but_legacy_remains_unaffected():
    value = AnnouncementRuleBinding(
        "raw", {"event": {"kind": "announcement.classified"}}
    )
    result = plan(value, config=UnreadableConfig())
    assert not result.queries and result.diagnostics[0].code == "invalid_rule_spec"
