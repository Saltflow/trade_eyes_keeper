"""Offline identity preview and explicit confirmation (S1, 2026-12-10).

Inference is never collection authority. Confirmation records the caller's
explicit user-confirmation receipt; hashes detect changes, not authenticate a
user. A future authenticated preview handler must supply that receipt. No DB,
network, clock reads, runtime wiring, or automatic confirmation occurs here.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import Mapping

from .announcement_rule_schema import AnnouncementRuleSpec, canonical_symbol

IDENTITY_VERSION = "announcement-identity-2026-12-10-v1"
CLASSIFIER_VERSION = "src.instruments.classifier@1d87e519"
MARKETS = frozenset({"A", "HK", "SGX", "US"})
SECURITY_TYPES = frozenset({"company", "fund", "reit"})
TYPE_NAMES = {
    "equity": "company",
    "company": "company",
    "fund": "fund",
    "reit": "reit",
    "index_etf": "fund",
    "sector_etf": "fund",
    "bond_etf": "fund",
    "commodity_etf": "fund",
    "active_fund": "fund",
}
MARKET_NAMES = {
    "A": "A",
    "a_share": "A",
    "HK": "HK",
    "hk": "HK",
    "SGX": "SGX",
    "sg": "SGX",
    "US": "US",
    "us": "US",
}
EXCHANGE_MARKETS = {
    "SSE": "A",
    "SZSE": "A",
    "HKEX": "HK",
    "SGX": "SGX",
    "NASDAQ": "US",
    "NYSE": "US",
    "AMEX": "US",
}


def _json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _hash(value: object) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _stamp(value: datetime | str) -> str:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError("aware_identity_timestamp_required")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class IdentityDiagnostic:
    code: str
    symbol: str
    detail: str


@dataclass(frozen=True)
class IdentitySnapshot:
    canonical_symbol: str
    market: str
    security_type: str
    source: str
    exchange: str | None
    name: str | None
    identity_status: str
    observed_at: str
    version: str
    evidence_source: str
    evidence_version: str
    evidence_json: str
    evidence_hash: str
    sha256: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class IdentityResolution:
    identity: IdentitySnapshot | None
    diagnostics: tuple[IdentityDiagnostic, ...] = ()


@dataclass(frozen=True)
class IdentityScope:
    """Rule-bound identity snapshot; to_dict is suitable for future storage."""

    rule_hash: str
    symbols: tuple[str, ...]
    identities: tuple[IdentitySnapshot, ...]
    identity_status: str
    observed_at: str
    version: str
    diagnostics: tuple[IdentityDiagnostic, ...]
    preview_hash: str | None
    confirmed_by: str | None
    confirmed_at: str | None
    sha256: str

    def to_dict(self) -> dict:
        # Lists rather than tuples make this a detached JSON-compatible projection.
        return json.loads(_json(asdict(self)))


def _seal(value):
    data = asdict(value)
    data.pop("sha256")
    return replace(value, sha256=_hash(data))


def _valid_hash(value) -> bool:
    return value.sha256 == _seal(value).sha256


def _symbol_fits(symbol: str, market: str) -> bool:
    patterns = {
        "A": r"\d{6}",
        "HK": r"\d{5}",
        "SGX": r"[A-Z0-9]+\.SI",
        "US": r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)?",
    }
    return bool(re.fullmatch(patterns.get(market, r"(?!)"), symbol))


def _source(market: str, security_type: str, exchange: str | None) -> str:
    if market != "A":
        return {"HK": "hkex", "SGX": "sgx", "US": "sec"}[market]
    if security_type == "company":
        return "cninfo"
    if exchange not in {"SSE", "SZSE"}:
        raise ValueError("mainland_fund_exchange_required")
    return "sse" if exchange == "SSE" else "cninfo"


def validate_identity(identity: IdentitySnapshot) -> None:
    """Structural/integrity checks only. This function never infers identity."""
    if not isinstance(identity, IdentitySnapshot) or not _valid_hash(identity):
        raise ValueError("identity_hash_mismatch")
    if identity.version != IDENTITY_VERSION:
        raise ValueError("identity_version_mismatch")
    if identity.identity_status not in {"inferred", "confirmed"}:
        raise ValueError("identity_status_invalid")
    if identity.market not in MARKETS or identity.security_type not in SECURITY_TYPES:
        raise ValueError("identity_market_or_type_unresolved")
    if canonical_symbol(
        identity.canonical_symbol
    ) != identity.canonical_symbol or not _symbol_fits(
        identity.canonical_symbol, identity.market
    ):
        raise ValueError("identity_symbol_market_conflict")
    if identity.exchange is not None and (
        EXCHANGE_MARKETS.get(identity.exchange) != identity.market
    ):
        raise ValueError("identity_exchange_market_conflict")
    if identity.source != _source(
        identity.market, identity.security_type, identity.exchange
    ):
        raise ValueError("identity_source_conflict")
    _stamp(identity.observed_at)
    if not identity.evidence_source or not identity.evidence_version:
        raise ValueError("identity_evidence_required")
    if _hash(json.loads(identity.evidence_json)) != identity.evidence_hash:
        raise ValueError("identity_evidence_hash_mismatch")


def infer_identity(
    symbol: str,
    *,
    observed_at: datetime | str,
    record: Mapping | None = None,
    evidence_source: str = "caller.identity_record",
    evidence_version: str = "caller-record-snapshot-v1",
) -> IdentityResolution:
    """Preview a local record or classifier inference, always marked inferred.

    Explicit record conflicts are not overwritten by heuristic fallback. With
    no record, the existing classifier is permitted ONLY in this preview API.
    A plausible ticker does not establish existence or official verification.
    """
    stamp = _stamp(observed_at)
    original = symbol
    try:
        symbol = canonical_symbol(symbol)
        data = dict(record) if record is not None else {}
        for field in ("canonical_symbol", "symbol", "code", "stock_code"):
            if field in data and canonical_symbol(data[field]) != symbol:
                raise ValueError("record_symbol_conflict")
        from ..instruments.classifier import classify_instrument, detect_market

        market = (
            MARKET_NAMES.get(data["market"])
            if "market" in data
            else {"a_share": "A", "hk": "HK", "sg": "SGX", "us": "US"}[
                detect_market(symbol)
            ]
        )
        if market not in MARKETS or not _symbol_fits(symbol, market):
            raise ValueError("market_unresolved_or_symbol_conflict")
        declared = [
            TYPE_NAMES.get(data[key])
            for key in ("security_type", "instrument_type")
            if key in data
        ]
        if declared and (None in declared or len(set(declared)) != 1):
            raise ValueError("security_type_unresolved_or_conflict")
        name = data.get("name")
        if name is not None and not isinstance(name, str):
            raise ValueError("invalid_identity_name")
        security_type = (
            declared[0]
            if declared
            else TYPE_NAMES[classify_instrument(symbol, name=name).value]
        )
        exchange = data.get("exchange")
        if exchange is None and market == "A":
            # Same exchange convention as normalize_yahoo_symbol; preview only.
            exchange = "SSE" if symbol.startswith(("5", "6", "9")) else "SZSE"
        if exchange is not None and EXCHANGE_MARKETS.get(exchange) != market:
            raise ValueError("exchange_market_conflict")
        source = _source(market, security_type, exchange)
        if "announcement_source" in data and data["announcement_source"] != source:
            raise ValueError("announcement_source_conflict")
        evidence = {
            "input_symbol": original,
            "record": data,
            "classifier_version": CLASSIFIER_VERSION,
            "policy": IDENTITY_VERSION,
            "inference_is_not_official_verification": True,
        }
        identity = _seal(
            IdentitySnapshot(
                symbol,
                market,
                security_type,
                source,
                exchange,
                name,
                "inferred",
                stamp,
                IDENTITY_VERSION,
                evidence_source if record is not None else "src.instruments.classifier",
                evidence_version if record is not None else CLASSIFIER_VERSION,
                _json(evidence),
                _hash(evidence),
                "",
            )
        )
        validate_identity(identity)
        return IdentityResolution(identity)
    except (ValueError, TypeError, KeyError) as exc:
        return IdentityResolution(
            None, (IdentityDiagnostic("identity_unresolved", str(original), str(exc)),)
        )


def configured_symbols(
    config: Mapping,
) -> tuple[tuple[str, ...], tuple[IdentityDiagnostic, ...]]:
    """Read the pool only when a caller has an explicit pool-scoped rule."""
    rows = config.get("stocks", [])
    if not isinstance(rows, (list, tuple)):
        return (), (
            IdentityDiagnostic("identity_unresolved", "", "invalid_config_pool"),
        )
    symbols, diagnostics = set(), []
    for row in rows:
        value = (
            row.get("code", row.get("stock_code")) if isinstance(row, Mapping) else row
        )
        try:
            symbols.add(canonical_symbol(value))
        except (ValueError, TypeError) as exc:
            diagnostics.append(
                IdentityDiagnostic("identity_unresolved", str(value), str(exc))
            )
    return tuple(sorted(symbols)), tuple(diagnostics)


def preview_rule_identities(
    spec: AnnouncementRuleSpec,
    config: Mapping,
    *,
    observed_at: datetime | str,
    records: Mapping[str, Mapping] | None = None,
    evidence_source: str | None = None,
    evidence_version: str = "caller-record-snapshot-v1",
) -> IdentityScope:
    """Preview explicit symbols or the current pool; freeze each inferred row.

    records is an optional local evidence snapshot. Otherwise only the existing
    config.instrument_catalog is consulted; this API never fetches identities.
    The caller may supply source/version labels for an existing local snapshot;
    explicit records are never mislabeled as config or official verification.
    """
    stamp = _stamp(observed_at)
    symbols, diagnostics = (
        (spec.symbols, ()) if spec.symbols is not None else configured_symbols(config)
    )
    diagnostics = list(diagnostics)
    source = (
        evidence_source
        if evidence_source is not None
        else (
            "caller.identity_records"
            if records is not None
            else "config.instrument_catalog"
        )
    )
    records = records if records is not None else config.get("instrument_catalog", {})
    indexed: dict[str, list[Mapping]] = {}
    if not isinstance(records, Mapping):
        raise TypeError("identity_records_must_be_mapping")
    for key, record in records.items():
        try:
            indexed.setdefault(canonical_symbol(key), []).append(record)
        except (ValueError, TypeError):
            continue  # Unrelated invalid catalog keys cannot expand this scope.
    identities = []
    for symbol in symbols:
        candidates = indexed.get(symbol, [])
        if len(candidates) > 1 and any(c != candidates[0] for c in candidates[1:]):
            diagnostics.append(
                IdentityDiagnostic(
                    "identity_unresolved", symbol, "conflicting_local_records"
                )
            )
            continue
        result = infer_identity(
            symbol,
            observed_at=stamp,
            record=candidates[0] if candidates else None,
            evidence_source=source,
            evidence_version=evidence_version,
        )
        if result.identity:
            identities.append(result.identity)
        diagnostics.extend(result.diagnostics)
    return _seal(
        IdentityScope(
            spec.sha256,
            symbols,
            tuple(identities),
            "inferred",
            stamp,
            IDENTITY_VERSION,
            tuple(diagnostics),
            None,
            None,
            None,
            "",
        )
    )


def validate_scope(scope: IdentityScope) -> None:
    if not isinstance(scope, IdentityScope) or not _valid_hash(scope):
        raise ValueError("identity_scope_hash_mismatch")
    if scope.version != IDENTITY_VERSION:
        raise ValueError("identity_scope_version_mismatch")
    if scope.identity_status not in {"inferred", "confirmed"}:
        raise ValueError("identity_scope_status_invalid")
    if scope.symbols != tuple(sorted(set(scope.symbols))):
        raise ValueError("identity_scope_symbols_not_canonical")
    if not isinstance(scope.rule_hash, str) or not re.fullmatch(
        r"[0-9a-f]{64}", scope.rule_hash
    ):
        raise ValueError("identity_rule_hash_required")
    _stamp(scope.observed_at)
    found = []
    for identity in scope.identities:
        validate_identity(identity)
        if identity.identity_status != scope.identity_status:
            raise ValueError("identity_scope_status_conflict")
        found.append(identity.canonical_symbol)
    if len(set(found)) != len(found) or not set(found) <= set(scope.symbols):
        raise ValueError("identity_scope_members_conflict")
    if found != sorted(found):
        raise ValueError("identity_scope_members_not_sorted")
    if scope.identity_status == "confirmed":
        if set(found) != set(scope.symbols) or scope.diagnostics:
            raise ValueError("identity_scope_incomplete")
        if not scope.confirmed_by or not scope.preview_hash or not scope.confirmed_at:
            raise ValueError("identity_confirmation_receipt_required")
        if _stamp(scope.confirmed_at) < _stamp(scope.observed_at):
            raise ValueError("identity_confirmation_predates_preview")
        original_preview = _seal(
            replace(
                scope,
                identity_status="inferred",
                preview_hash=None,
                confirmed_by=None,
                confirmed_at=None,
                identities=tuple(
                    _seal(replace(i, identity_status="inferred"))
                    for i in scope.identities
                ),
            )
        )
        if scope.preview_hash != original_preview.sha256:
            raise ValueError("identity_confirmed_preview_hash_mismatch")
    elif any(
        value is not None
        for value in (scope.preview_hash, scope.confirmed_by, scope.confirmed_at)
    ):
        raise ValueError("inferred_scope_cannot_have_confirmation_receipt")


def confirm_rule_identities(
    preview: IdentityScope,
    *,
    expected_preview_hash: str,
    accepted: bool,
    confirmed_by: str,
    confirmed_at: datetime | str,
) -> IdentityScope:
    """Promote exactly the displayed preview after explicit user confirmation.

    Does not save to a DB or modify the rule. Store this returned scope beside
    the immutable spec in a future authenticated adapter.
    """
    validate_scope(preview)
    if accepted is not True:
        raise ValueError("identity_confirmation_required")
    if preview.identity_status != "inferred" or preview.sha256 != expected_preview_hash:
        raise ValueError("identity_preview_changed_or_already_confirmed")
    if not isinstance(confirmed_by, str) or not confirmed_by.strip():
        raise ValueError("identity_confirmation_actor_required")
    confirmed = _seal(
        replace(
            preview,
            identity_status="confirmed",
            preview_hash=preview.sha256,
            identities=tuple(
                _seal(replace(i, identity_status="confirmed"))
                for i in preview.identities
            ),
            confirmed_by=confirmed_by.strip(),
            confirmed_at=_stamp(confirmed_at),
        )
    )
    validate_scope(confirmed)
    return confirmed


def load_identity_scope(value: Mapping) -> IdentityScope:
    """Validate a saved JSON projection without resolving or refreshing it."""
    data = dict(value)
    data["symbols"] = tuple(data["symbols"])
    data["identities"] = tuple(IdentitySnapshot(**row) for row in data["identities"])
    data["diagnostics"] = tuple(
        IdentityDiagnostic(**row) for row in data["diagnostics"]
    )
    scope = IdentityScope(**data)
    validate_scope(scope)
    return scope
