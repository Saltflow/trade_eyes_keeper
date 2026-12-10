"""Synthetic identity contracts; no claim that these fixtures are official data."""

import hashlib
import json
import sqlite3
from dataclasses import FrozenInstanceError, replace

import pytest
import requests

from src.triggers.announcement_identity import (
    confirm_rule_identities,
    infer_identity,
    load_identity_scope,
    preview_rule_identities,
    validate_identity,
    validate_scope,
)
from src.triggers.announcement_keywords import NORMALIZATION_VERSION
from src.triggers.announcement_rule_schema import normalize_announcement_rule

NOW = "2026-12-10T09:00:00+08:00"
CONFIRMED_AT = "2026-12-10T09:01:00+08:00"
COMPANY = {
    "market": "A",
    "security_type": "company",
    "exchange": "SZSE",
    "name": "Synthetic identity fixture",
}


@pytest.fixture(autouse=True)
def forbid_network_and_db(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("identity API must not use network or DB")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)


def rule(symbols=("000958",)):
    event = {
        "kind": "announcement.classified",
        "policy_version": "announcement_v1",
        "selection": "keyword",
        "keywords": ["资产注入"],
        "synonyms_version": "literal-only",
        "normalization_version": NORMALIZATION_VERSION,
    }
    if symbols is not None:
        event["symbols"] = list(symbols)
    return normalize_announcement_rule({"event": event})


def confirmed(preview, **changes):
    return confirm_rule_identities(
        preview,
        **{
            "expected_preview_hash": preview.sha256,
            "accepted": True,
            "confirmed_by": "synthetic-user",
            "confirmed_at": CONFIRMED_AT,
            **changes,
        },
    )


def test_explicit_company_preview_confirmation_and_json_roundtrip(monkeypatch):
    from src.instruments import classifier

    def no_guess(*args, **kwargs):
        pytest.fail("explicit A/company fixture must not need code inference")

    monkeypatch.setattr(classifier, "detect_market", no_guess)
    monkeypatch.setattr(classifier, "classify_instrument", no_guess)
    preview = preview_rule_identities(
        rule(), {}, observed_at=NOW, records={"000958": COMPANY}
    )
    assert preview.identity_status == "inferred"
    identity = preview.identities[0]
    assert (
        identity.canonical_symbol,
        identity.market,
        identity.security_type,
        identity.source,
    ) == ("000958", "A", "company", "cninfo")
    assert (
        identity.evidence_source and identity.evidence_version and identity.observed_at
    )
    assert json.loads(identity.evidence_json)["record"] == COMPANY
    assert len(identity.evidence_hash) == len(identity.sha256) == 64
    result = confirmed(preview)
    assert result.identity_status == result.identities[0].identity_status == "confirmed"
    assert result.preview_hash == preview.sha256
    assert result.rule_hash == rule().sha256
    assert result.confirmed_by == "synthetic-user"
    assert load_identity_scope(json.loads(json.dumps(result.to_dict()))) == result
    assert preview.identity_status == "inferred"  # No mutation during confirmation.
    with pytest.raises(FrozenInstanceError):
        result.identity_status = "inferred"
    projection = result.to_dict()
    projection["identities"][0]["name"] = "changed"
    with pytest.raises(ValueError, match="hash_mismatch"):
        load_identity_scope(projection)


@pytest.mark.parametrize(
    "symbol,market,kind,source",
    [
        ("000958", "A", "company", "cninfo"),
        ("510880", "A", "fund", "sse"),
        ("508091", "A", "reit", "sse"),
        ("159655", "A", "fund", "cninfo"),
        ("700.HK", "HK", "company", "hkex"),
        ("C38U.SI", "SGX", "company", "sgx"),
        ("AAPL", "US", "company", "sec"),
        ("VOO", "US", "fund", "sec"),
    ],
)
def test_heuristic_is_only_an_inferred_preview(symbol, market, kind, source):
    result = infer_identity(symbol, observed_at=NOW)
    assert not result.diagnostics
    identity = result.identity
    assert identity.identity_status == "inferred"
    assert (identity.market, identity.security_type, identity.source) == (
        market,
        kind,
        source,
    )
    assert identity.evidence_source == "src.instruments.classifier"
    assert json.loads(identity.evidence_json)["inference_is_not_official_verification"]


def test_configured_reit_overrides_heuristic_but_is_still_inferred():
    result = infer_identity(
        "C38U.SI",
        observed_at=NOW,
        record={
            "instrument_type": "reit",
            "exchange": "SGX",
            "name": "Synthetic REIT",
        },
    )
    assert result.identity.security_type == "reit"
    assert result.identity.identity_status == "inferred"


def test_caller_records_preserve_provenance_without_claiming_config_or_official_source():
    preview = preview_rule_identities(
        rule(),
        {},
        observed_at=NOW,
        records={"000958": COMPANY},
        evidence_source="synthetic.local_fixture",
        evidence_version="fixture-v1",
    )
    identity = confirmed(preview).identities[0]
    assert identity.evidence_source == "synthetic.local_fixture"
    assert identity.evidence_version == "fixture-v1"
    assert json.loads(identity.evidence_json)["record"] == COMPANY


@pytest.mark.parametrize(
    "symbol,record",
    [
        ("??", None),
        ("1234567", None),
        ("000958", {"market": "US"}),
        ("000958", {"market": "invalid"}),
        ("000958", {"exchange": "SGX"}),
        ("000958", {"security_type": "unknown"}),
        ("000958", {"security_type": "company", "instrument_type": "reit"}),
        ("000958", {"code": "601088"}),
        ("000958", {"announcement_source": "sec"}),
        ("000958", {"name": 123}),
    ],
)
def test_conflicts_and_unknowns_never_make_an_identity(symbol, record):
    result = infer_identity(symbol, observed_at=NOW, record=record)
    assert result.identity is None
    assert result.diagnostics[0].code == "identity_unresolved"


@pytest.mark.parametrize(
    "changes",
    [
        {"accepted": False},
        {"accepted": 1},
        {"expected_preview_hash": "changed"},
        {"confirmed_by": " "},
        {"confirmed_at": "2026-12-10T08:59:59+08:00"},
        {"confirmed_at": "2026-12-10T09:01:00"},
    ],
)
def test_confirmation_requires_explicit_receipt_and_exact_preview(changes):
    preview = preview_rule_identities(
        rule(), {}, observed_at=NOW, records={"000958": COMPANY}
    )
    with pytest.raises(ValueError):
        confirmed(preview, **changes)


def test_malformed_preview_and_identity_are_not_confirmable():
    preview = preview_rule_identities(
        rule(), {}, observed_at=NOW, records={"000958": COMPANY}
    )
    with pytest.raises(ValueError, match="hash_mismatch"):
        confirmed(replace(preview, symbols=("601088",)))
    with pytest.raises(ValueError, match="hash_mismatch"):
        validate_identity(replace(preview.identities[0], source="sec"))
    with pytest.raises(ValueError):
        confirmed(confirmed(preview))
    broken = preview_rule_identities(
        rule(), {}, observed_at=NOW, records={"000958": {"market": "unknown"}}
    )
    with pytest.raises(ValueError, match="incomplete"):
        confirmed(broken)


def test_scope_is_deterministic_and_pool_preview_shows_each_current_member():
    spec = rule(None)
    config = {
        "stocks": ["000958", {"code": "00700"}, "000958"],
        "instrument_catalog": {"000958": COMPANY},
    }
    preview = preview_rule_identities(spec, config, observed_at=NOW)
    assert preview.symbols == ("000958", "00700")
    assert len(preview.identities) == 2
    assert preview == preview_rule_identities(spec, config, observed_at=NOW)
    snapshot = confirmed(preview)
    config["stocks"].append("AAPL")
    updated = preview_rule_identities(spec, config, observed_at=NOW)
    assert "AAPL" not in snapshot.symbols and "AAPL" in updated.symbols
    assert preview.sha256 != updated.sha256
    validate_scope(snapshot)


def test_ambiguous_catalog_keys_and_bad_pool_entries_are_diagnostic():
    preview = preview_rule_identities(
        rule(["00700"]),
        {},
        observed_at=NOW,
        records={
            "700": {"security_type": "company"},
            "00700": {"security_type": "fund"},
        },
    )
    assert not preview.identities
    assert preview.diagnostics[0].detail == "conflicting_local_records"
    pool = preview_rule_identities(
        rule(None), {"stocks": [958, "???"]}, observed_at=NOW
    )
    assert not pool.symbols and len(pool.diagnostics) == 2
    with pytest.raises(ValueError):
        confirmed(pool)


def test_empty_pool_can_be_confirmed_but_does_not_confirm_future_members():
    preview = preview_rule_identities(rule(None), {"stocks": []}, observed_at=NOW)
    assert confirmed(preview).symbols == ()


def test_aware_time_required_even_for_preview():
    with pytest.raises(ValueError, match="aware_identity_timestamp_required"):
        infer_identity("000958", observed_at="2026-12-10T09:00:00")


def test_confirmed_receipt_must_reference_the_actual_displayed_preview():
    preview = preview_rule_identities(
        rule(), {}, observed_at=NOW, records={"000958": COMPANY}
    )
    data = confirmed(preview).to_dict()
    data["preview_hash"] = "0" * 64
    # Even a correctly checksummed container cannot reference a different preview.
    content = {key: value for key, value in data.items() if key != "sha256"}
    data["sha256"] = hashlib.sha256(
        json.dumps(
            content, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    with pytest.raises(ValueError, match="identity_confirmed_preview_hash_mismatch"):
        load_identity_scope(data)
