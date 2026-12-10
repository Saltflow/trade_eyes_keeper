"""Versioned announcement preset metadata and offline selector validation.

No document classification, identity lookup, acquisition, DB or runtime wiring.
Design status C is a target contract, not a claim of runtime support. Query
results keep design status separate from security-type applicability and readiness.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

from .announcement_keywords import (
    AliasCatalog,
    KeywordSelection,
    compile_selection,
    content_hash,
)

REGISTRY_VERSION = "announcement-presets-2026-12-10-v1"
REGISTRY_PATH = (
    Path(__file__).with_name("data") / "announcement_categories" / "presets_v1.json"
)
CATEGORY_IDS = frozenset(f"C{i:02d}" for i in range(1, 16))
MARKETS = ("A_company", "A_fund", "HK", "SGX", "US")
SECURITY_TYPES = frozenset({"company", "fund", "REIT"})
SUPPORT_STATUSES = frozenset({"V", "C", "U", "N"})


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _unique(values: Any, reason: str) -> None:
    _require(isinstance(values, list), reason)
    _require(all(_text(v) for v in values), reason)
    _require(len(values) == len(set(values)), reason)


def _hash(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _json_object(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        _require(key not in result, f"duplicate_json_key:{key}")
        result[key] = value
    return result


def _validate(data: dict) -> None:
    """Validate a full matrix and references, even if its hash was recomputed."""
    _require(_text(data["version"]), "invalid_version")
    _require(
        _hash(data["sha256"]) and content_hash(data) == data["sha256"],
        "registry_hash_mismatch",
    )
    _require(data["markets"] == list(MARKETS), "invalid_market_matrix")
    _unique(data["security_types"], "invalid_security_types")
    _require(set(data["security_types"]) == SECURITY_TYPES, "invalid_security_types")
    _unique(data["stages"], "invalid_stages")
    _require("unknown" in data["stages"], "missing_unknown_stage")
    _unique(data["evidence_levels"], "invalid_evidence_levels")
    _require(
        set(data["support_statuses"]) == SUPPORT_STATUSES, "invalid_support_statuses"
    )

    categories = data["categories"]
    _require(
        isinstance(categories, list) and len(categories) == 15, "incomplete_categories"
    )
    _unique([c["id"] for c in categories], "duplicate_category_id")
    _unique([c["key"] for c in categories], "duplicate_category_key")
    _require({c["id"] for c in categories} == CATEGORY_IDS, "unknown_category_id")
    _require(
        not {c["key"] for c in categories} & CATEGORY_IDS, "ambiguous_category_key"
    )
    evidence = data["evidence"]
    _require(isinstance(evidence, list) and bool(evidence), "missing_evidence")
    _unique([e["id"] for e in evidence], "duplicate_evidence_id")
    sources = {e["id"]: e for e in evidence}
    for entry in evidence:
        _require(_text(entry["kind"]) and _text(entry["location"]), "invalid_evidence")
        _require(_hash(entry["sha256"]), "invalid_evidence_hash")
        path = PurePosixPath(entry["path"])
        _require(
            not path.is_absolute() and ".." not in path.parts and ":" not in str(path),
            "invalid_evidence_path",
        )

    def refs(values: Any) -> None:
        _unique(values, "invalid_evidence_refs")
        _require(
            bool(values) and set(values) <= sources.keys(), "missing_evidence_reference"
        )

    for category in categories:
        _require(
            all(
                _text(category[k])
                for k in ("name", "evidence_requirement", "must_not_infer")
            ),
            "missing_category_boundary",
        )
        _unique(category["aliases"], "invalid_category_aliases")
        _unique(category["applicable_markets"], "invalid_applicable_markets")
        _require(set(category["applicable_markets"]) <= set(MARKETS), "unknown_market")
        _unique(category["security_types"], "invalid_category_security_types")
        _require(
            bool(category["security_types"])
            and set(category["security_types"]) <= SECURITY_TYPES,
            "unknown_security_type",
        )
        _unique(category["evidence_levels"], "invalid_category_evidence_levels")
        _require(
            bool(category["evidence_levels"])
            and set(category["evidence_levels"]) <= set(data["evidence_levels"]),
            "unknown_evidence_level",
        )
        stage = category["stage_support"]
        _unique(stage["values"], "invalid_category_stages")
        _require(
            set(stage["values"]) <= set(data["stages"])
            and stage["default"] == "unknown"
            and stage["requires_explicit_evidence"] is True,
            "invalid_stage_contract",
        )
        refs(category["evidence_refs"])

    cells = data["matrix"]
    _require(isinstance(cells, list) and len(cells) == 75, "incomplete_support_matrix")
    expected = {(cid, market) for cid in CATEGORY_IDS for market in MARKETS}
    keys = [(c["category_id"], c["market"]) for c in cells]
    _require(
        len(set(keys)) == len(keys) and set(keys) == expected, "invalid_matrix_keys"
    )
    for cell in cells:
        state = cell["status"]
        _require(state in SUPPORT_STATUSES, "unknown_support_status")
        _require(
            cell["runtime_validation"] in {"unverified", "verified"},
            "invalid_runtime_validation",
        )
        _require(_text(cell["signal_contract"]), "missing_signal_contract")
        refs(cell["evidence_refs"])
        if state in {"C", "U"}:
            _require(_text(cell["gap"]), "missing_evidence_gap")
            _unique(cell["acceptance_conditions"], "invalid_acceptance_conditions")
            _require(
                bool(cell["acceptance_conditions"]), "missing_acceptance_conditions"
            )
        if state == "N":
            _require(_text(cell["unsupported_reason"]), "missing_unsupported_reason")
        if state == "V":
            _require(
                cell["runtime_validation"] == "verified",
                "V_without_runtime_verification",
            )
            replay = [
                sources[r]
                for r in cell["evidence_refs"]
                if sources[r]["kind"] == "classification_replay"
            ]
            _require(bool(replay), "V_without_classification_replay")
            for proof in replay:
                refs(proof["fixture_refs"])
                refs(proof["design_refs"])
                _require(
                    all(
                        sources[r]["kind"].endswith("fixture")
                        for r in proof["fixture_refs"]
                    ),
                    "V_without_fixture_basis",
                )
                _require(
                    all(
                        sources[r]["kind"] == "design_contract"
                        for r in proof["design_refs"]
                    ),
                    "V_without_design_basis",
                )
                _require(
                    proof["passed"] is True
                    and bool(proof["positive_ids"])
                    and bool(proof["negative_ids"]),
                    "V_without_positive_negative_replay",
                )
    for category in categories:
        actual = {
            c["market"]
            for c in cells
            if c["category_id"] == category["id"] and c["status"] != "N"
        }
        _require(
            actual == set(category["applicable_markets"]),
            "market_applicability_mismatch",
        )

    subtypes = data["document_subtypes"]
    _unique([s["id"] for s in subtypes], "duplicate_subtype_id")
    _require(
        not {s["id"] for s in subtypes}
        & (CATEGORY_IDS | {c["key"] for c in categories}),
        "subtype_is_not_category",
    )
    for subtype in subtypes:
        _require(
            _text(subtype["name"]) and _text(subtype["boundary"]),
            "missing_subtype_boundary",
        )
        _unique(subtype["markets"], "invalid_subtype_markets")
        _require(
            bool(subtype["markets"]) and set(subtype["markets"]) <= set(MARKETS),
            "unknown_subtype_market",
        )
        _require(
            subtype["routine"] is True and subtype["include_routine_required"] is True,
            "invalid_routine_contract",
        )
        _require(
            set(subtype["conditional_categories"]) <= CATEGORY_IDS,
            "unknown_subtype_category",
        )
        _require(
            subtype["stage_if_evidenced"] in data["stages"], "unknown_subtype_stage"
        )
        refs(subtype["evidence_refs"])
    for relation in data["relationships"]:
        _require(
            relation["source"] in CATEGORY_IDS and relation["target"] in CATEGORY_IDS,
            "invalid_relationship_reference",
        )
        _require(
            _text(relation["condition"])
            and relation["same_document_event"] is True
            and relation["automatic_for_all_c14"] is False,
            "invalid_derivation_contract",
        )
    boundary = data["boundaries"]
    _require(
        boundary["hk_repurchase"]["excluded_subtype"] in {s["id"] for s in subtypes},
        "missing_boundary_subtype",
    )
    _require(
        boundary["sgx_general"]["fallback_category"] in CATEGORY_IDS,
        "missing_fallback_reference",
    )
    for key, value in boundary["sec"].items():
        if key.endswith("_not_sufficient_for"):
            _require(set(value) <= CATEGORY_IDS, "invalid_sec_boundary_reference")


@dataclass(frozen=True)
class CategoryRegistry:
    version: str
    sha256: str
    _json: str

    @property
    def data(self) -> dict:
        """Return an isolated copy; editing a preview cannot mutate the registry."""
        return json.loads(self._json)


def load_registry(
    version: str, path: Path | None = None, *, expected_hash: str | None = None
) -> CategoryRegistry:
    try:
        raw = (path or REGISTRY_PATH).read_text("utf-8")
        data = json.loads(raw, object_pairs_hook=_json_object)
        _require(data["version"] == version, "registry_version_mismatch")
        _validate(data)
        if expected_hash is not None:
            _require(data["sha256"] == expected_hash, "stored_registry_hash_mismatch")
        return CategoryRegistry(data["version"], data["sha256"], raw)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"invalid_registry_structure:{exc}") from exc


def _target(
    market: str | None, symbol: str | None, security_type: str | None
) -> str | None:
    if symbol is not None:
        _require(
            _text(symbol) and market is not None, "symbol_requires_explicit_market"
        )
    if security_type is not None:
        _require(security_type in SECURITY_TYPES, "unknown_security_type")
    if market == "A":
        _require(security_type is not None, "A_requires_verified_security_type")
        market = "A_company" if security_type == "company" else "A_fund"
    _require(market is None or market in MARKETS, "unknown_market")
    if market == "A_company":
        _require(security_type in {None, "company"}, "market_security_type_conflict")
    if market == "A_fund":
        _require(
            security_type in {None, "fund", "REIT"}, "market_security_type_conflict"
        )
    return market


def _ids(values: Sequence[str], records: list[dict], *, allow_keys: bool) -> list[str]:
    _require(not isinstance(values, str) and bool(values), "empty_or_invalid_selection")
    lookup = {r["id"]: r["id"] for r in records}
    if allow_keys:
        lookup.update({r["key"]: r["id"] for r in records})
    result = []
    for value in values:
        _require(
            isinstance(value, str) and value in lookup, f"unknown_selection_id:{value}"
        )
        if lookup[value] not in result:
            result.append(lookup[value])
    return result


def query_categories(
    registry: CategoryRegistry,
    categories: Sequence[str],
    *,
    market: str | None = None,
    symbol: str | None = None,
    security_type: str | None = None,
) -> dict:
    """Metadata only. A symbol is an audit label, never an identity heuristic."""
    market = _target(market, symbol, security_type)
    data = registry.data
    ids = _ids(categories, data["categories"], allow_keys=True)
    selected = [next(c for c in data["categories"] if c["id"] == cid) for cid in ids]
    support = []
    for cid in ids:
        category = next(c for c in selected if c["id"] == cid)
        for cell in data["matrix"]:
            if cell["category_id"] != cid or (market and cell["market"] != market):
                continue
            cell = dict(cell)
            cell["design_status"] = cell["status"]
            cell["symbol"] = symbol
            diagnostics = []
            inferred_scope = (
                "company"
                if cell["market"] == "A_company"
                else "fund"
                if cell["market"] == "A_fund"
                else None
            )
            target_type = security_type or inferred_scope
            if (
                target_type is not None
                and target_type not in category["security_types"]
            ):
                cell["status"] = "N"
                cell["unsupported_reason"] = (
                    "证券类型不适用；不得将管理人/公司事件归入产品或反之"
                )
            elif (
                target_type is None
                and set(category["security_types"]) != SECURITY_TYPES
            ):
                cell["status"] = "U"
                diagnostics.append("security_type_evidence_required")
                cell["gap"] = "需要明确证券类型，不能从symbol猜测；" + (
                    cell["gap"] or ""
                )
            if cell["runtime_validation"] != "verified":
                diagnostics.append("category_runtime_unverified")
            cell["ready_for_classification"] = (
                cell["status"] in {"V", "C"}
                and cell["runtime_validation"] == "verified"
            )
            cell["diagnostics"] = diagnostics
            support.append(cell)
    return {
        "version": registry.version,
        "sha256": registry.sha256,
        "selected_categories": selected,
        "support": support,
        "relationships": [
            r for r in data["relationships"] if r["source"] in ids or r["target"] in ids
        ],
    }


def query_document_subtypes(
    registry: CategoryRegistry,
    document_subtypes: Sequence[str],
    *,
    market: str | None = None,
) -> dict:
    market = _target(market, None, None)
    data = registry.data
    ids = _ids(document_subtypes, data["document_subtypes"], allow_keys=False)
    selected = [
        next(s for s in data["document_subtypes"] if s["id"] == sid) for sid in ids
    ]
    diagnostics = [
        f"subtype_not_applicable:{s['id']}:{market}"
        for s in selected
        if market and market not in s["markets"]
    ]
    return {
        "version": registry.version,
        "document_subtypes": selected,
        "diagnostics": diagnostics,
    }


@dataclass(frozen=True)
class SelectorValidation:
    valid: bool
    selection: str
    operator: str | None
    keywords: KeywordSelection | None
    category_preview: dict | None
    subtype_preview: dict | None
    diagnostics: tuple[str, ...]


def validate_selector(
    registry: CategoryRegistry,
    *,
    selection: str,
    categories: Sequence[str] = (),
    keywords: Sequence[str] = (),
    topics: Sequence[str] = (),
    operator: str | None = None,
    market: str | None = None,
    symbol: str | None = None,
    security_type: str | None = None,
    document_subtypes: Sequence[str] = (),
    include_routine: bool = False,
    synonyms_version: str = "literal-only",
    alias_catalog: AliasCatalog | None = None,
) -> SelectorValidation:
    """Validate a prospective selector without classifying or scheduling events.

    valid means structurally valid only. C/U previews explicitly remain unverified.
    Keyword-only never queries category support. OR never silently drops a branch.
    """
    compiled = None
    category_preview = None
    subtype_preview = None
    diagnostics = []
    resolved_operator = None
    try:
        _require(
            selection in {"keyword", "category", "both", "subtypes"}, "unknown_selector"
        )
        if selection == "keyword" and market == "A" and security_type is None:
            # Both mainland columns use a title. Keyword validation needs no
            # category-level company/fund inference to accept this market.
            _require(symbol is None or _text(symbol), "invalid_symbol")
            target = market
        else:
            target = _target(market, symbol, security_type)
        _require(type(include_routine) is bool, "include_routine_must_be_boolean")
        for values in (categories, keywords, topics, document_subtypes):
            _require(not isinstance(values, str), "selection_lists_required")
        if selection == "both":
            resolved_operator = "OR" if operator is None else operator
            _require(resolved_operator in {"OR", "AND"}, "invalid_selector_operator")
        else:
            _require(operator is None, "operator_requires_both")
        if selection in {"keyword", "both"}:
            compiled = compile_selection(
                keywords=keywords,
                topics=topics,
                synonyms_version=synonyms_version,
                catalog=alias_catalog,
            )
            diagnostics.extend(compiled.diagnostics)
            if target == "US":
                diagnostics.append(
                    "US_keywords_require_explicit_substantive_description"
                )
        else:
            _require(not keywords and not topics, "keywords_require_keyword_branch")
        if selection in {"category", "both"}:
            category_preview = query_categories(
                registry,
                categories,
                market=target,
                symbol=symbol,
                security_type=security_type,
            )
            for cell in category_preview["support"]:
                diagnostics.append(
                    f"category_support:{cell['category_id']}:{cell['market']}:{cell['status']}:{cell['runtime_validation']}"
                )
            if target:
                _require(
                    all(c["status"] != "N" for c in category_preview["support"]),
                    "selected_category_not_applicable",
                )
        else:
            _require(not categories, "categories_require_category_branch")
        if selection == "subtypes":
            subtype_preview = query_document_subtypes(
                registry, document_subtypes, market=target
            )
            _require(
                include_routine, "routine_subtype_requires_explicit_include_routine"
            )
            diagnostics.extend(subtype_preview["diagnostics"])
            _require(
                not subtype_preview["diagnostics"], "selected_subtype_not_applicable"
            )
        else:
            _require(
                not document_subtypes,
                "document_subtypes_require_explicit_subtypes_selector",
            )
    except (ValueError, TypeError) as exc:
        diagnostics.append(str(exc))
        return SelectorValidation(
            False,
            selection,
            resolved_operator,
            compiled,
            category_preview,
            subtype_preview,
            tuple(diagnostics),
        )
    return SelectorValidation(
        True,
        selection,
        resolved_operator,
        compiled,
        category_preview,
        subtype_preview,
        tuple(diagnostics),
    )
