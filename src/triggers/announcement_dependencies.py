"""S1 pure query planning from rule-bound confirmed identities only.

No provider/classifier calls, DB writes, scheduling or runtime integration.
Slot constants implement design 5.1, not a timer. The current pool may shrink;
new members need fresh preview/confirmation and never inherit another rule's
confirmation. Query scopes stay at exact security level, not guessed issuers.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Mapping, Sequence

from zoneinfo import ZoneInfo

from .announcement_identity import (
    MARKETS,
    IdentityScope,
    IdentitySnapshot,
    configured_symbols,
    validate_scope,
)
from .announcement_rule_schema import KIND, AnnouncementRuleSpec

WEEKDAY_SLOTS = frozenset({"09:50", "11:00", "13:30", "14:30", "19:00"})
WEEKEND_SLOTS = frozenset({"10:00", "14:00", "19:00"})


@dataclass(frozen=True)
class AnnouncementRuleBinding:
    """rule_ref must identify owner/rule/revision in the eventual caller.

    Legacy mappings are accepted only to ignore them without imposing new
    identity fields. New rules must be validated AnnouncementRuleSpec objects.
    """

    rule_ref: str
    spec: AnnouncementRuleSpec | Mapping
    identities: IdentityScope | None = None
    state: str = "active"


@dataclass(frozen=True)
class PlanningDiagnostic:
    code: str
    rule_ref: str
    symbol: str
    detail: str


@dataclass(frozen=True)
class AnnouncementQuery:
    source: str
    canonical_symbol: str
    market: str
    security_type: str
    rule_refs: tuple[str, ...]
    identity_hashes: tuple[str, ...]

    @property
    def query_scope(self) -> dict:
        return {"kind": "security", "symbol": self.canonical_symbol}

    def to_dict(self) -> dict:
        return {**asdict(self), "query_scope": self.query_scope}


@dataclass(frozen=True)
class AnnouncementPlan:
    queries: tuple[AnnouncementQuery, ...]
    diagnostics: tuple[PlanningDiagnostic, ...]

    @property
    def sources(self) -> tuple[str, ...]:
        return tuple(sorted({query.source for query in self.queries}))


def _identity_key(identity: IdentitySnapshot) -> tuple[str, ...]:
    # Cosmetic names/evidence acquisition times may differ. Routing identity
    # must agree; conflicts cannot be "resolved" by dedup or market filtering.
    return (
        identity.market,
        identity.security_type,
        identity.source,
        identity.exchange or "",
    )


def plan_announcement_dependencies(
    config: Mapping,
    rules: Sequence[AnnouncementRuleBinding],
    *,
    slot_at: datetime,
    markets: Sequence[str] | None = None,
) -> AnnouncementPlan:
    """Plan a logical scheduled slot, using no current-time or external state.

    New-rule input is an envelope: spec + its confirmed identity scope. The
    planner validates the hashes and spec binding each time. Inferred/missing
    identities are diagnostic only, even if another rule confirmed that symbol.
    Non-slot times produce no query; this does not schedule or catch up slots.
    """
    diagnostics: list[PlanningDiagnostic] = []

    def diagnostic(code, ref="", symbol="", detail=""):
        diagnostics.append(PlanningDiagnostic(code, ref, symbol, detail))

    def result(queries=()):
        return AnnouncementPlan(
            tuple(queries),
            tuple(
                sorted(
                    set(diagnostics),
                    key=lambda d: (d.rule_ref, d.symbol, d.code, d.detail),
                )
            ),
        )

    active = []
    for binding in rules:
        if not isinstance(binding, AnnouncementRuleBinding):
            raise TypeError("announcement_rule_binding_required")
        if binding.state != "active":
            continue
        if isinstance(binding.spec, Mapping):
            event = binding.spec.get("event")
            if not isinstance(event, Mapping) or event.get("kind") != KIND:
                continue
            diagnostic(
                "invalid_rule_spec",
                binding.rule_ref,
                detail="validated_announcement_spec_required",
            )
            continue
        if not isinstance(binding.spec, AnnouncementRuleSpec):
            diagnostic("invalid_rule_spec", binding.rule_ref)
            continue
        active.append(binding)
    if not active:
        return result()  # In particular, do not access config or its pool.
    if (
        not isinstance(slot_at, datetime)
        or slot_at.tzinfo is None
        or slot_at.utcoffset() is None
    ):
        raise ValueError("aware_slot_timestamp_required")
    local = slot_at.astimezone(ZoneInfo("Asia/Shanghai"))
    weekend = local.weekday() >= 5
    slots = WEEKEND_SLOTS if weekend else WEEKDAY_SLOTS
    if local.strftime("%H:%M") not in slots or local.second or local.microsecond:
        diagnostic("not_announcement_collection_slot")
        return result()
    if markets is not None and (
        isinstance(markets, str) or not set(markets) <= MARKETS
    ):
        raise ValueError("unsupported_market_filter")
    allowed = set(MARKETS if markets is None else markets)
    if weekend:
        allowed &= {"A"}
    if not allowed:
        return result()

    refs: dict[str, list[AnnouncementRuleBinding]] = {}
    for binding in active:
        if not isinstance(binding.rule_ref, str) or not binding.rule_ref.strip():
            raise ValueError("nonempty_rule_ref_required")
        refs.setdefault(binding.rule_ref, []).append(binding)
    candidates: dict[str, list[tuple[AnnouncementRuleBinding, IdentitySnapshot]]] = {}
    pool = None
    for ref, duplicates in sorted(refs.items()):
        binding = duplicates[0]
        if any(row != binding for row in duplicates[1:]):
            diagnostic("identity_unresolved", ref, detail="conflicting_rule_ref")
            continue
        scope = binding.identities
        if scope is None:
            diagnostic("identity_confirmation_required", ref, detail="missing_snapshot")
            continue
        try:
            validate_scope(scope)
        except (TypeError, ValueError, KeyError) as exc:
            diagnostic("identity_unresolved", ref, detail=str(exc))
            continue
        if scope.identity_status != "confirmed":
            diagnostic("identity_confirmation_required", ref, detail="inferred_only")
            for issue in scope.diagnostics:
                diagnostic(issue.code, ref, issue.symbol, issue.detail)
            continue
        if scope.rule_hash != binding.spec.sha256:
            diagnostic("identity_confirmation_required", ref, detail="rule_changed")
            continue
        if binding.spec.symbols is not None:
            symbols = binding.spec.symbols
            if symbols != scope.symbols:
                diagnostic("identity_unresolved", ref, detail="explicit_scope_conflict")
                continue
        else:
            if pool is None:
                pool = configured_symbols(config)
            symbols, pool_issues = pool
            for issue in pool_issues:
                diagnostic(issue.code, ref, issue.symbol, issue.detail)
        identities = {row.canonical_symbol: row for row in scope.identities}
        for symbol in symbols:
            identity = identities.get(symbol)
            if identity is None:
                diagnostic(
                    "identity_confirmation_required",
                    ref,
                    symbol,
                    "pool_member_not_in_confirmed_snapshot",
                )
                continue
            candidates.setdefault(symbol, []).append((binding, identity))

    queries = []
    for symbol, rows in sorted(candidates.items()):
        if len({_identity_key(identity) for _, identity in rows}) != 1:
            for binding, _ in rows:
                diagnostic(
                    "identity_unresolved",
                    binding.rule_ref,
                    symbol,
                    "conflicting_confirmed_identities",
                )
            continue
        identity = rows[0][1]
        if identity.market not in allowed:
            for binding, _ in rows:
                diagnostic(
                    "market_filtered",
                    binding.rule_ref,
                    symbol,
                    "weekend_A_only" if weekend else "explicit_market_filter",
                )
            continue
        for binding, _ in rows:
            fields = binding.spec.to_dict()["event"]["keyword_fields"]
            required = "primaryDocDescription" if identity.market == "US" else "title"
            if required not in fields:
                diagnostic(
                    "keyword_field_unavailable",
                    binding.rule_ref,
                    symbol,
                    f"explicit_{required}_required",
                )
            elif identity.market == "US":
                diagnostic(
                    "keyword_field_conditional",
                    binding.rule_ref,
                    symbol,
                    "SEC_description_must_be_substantive_not_form_label",
                )
            for term in binding.spec.selection.terms:
                if term.alias_id and (
                    identity.market not in term.markets
                    or not set(fields) & set(term.fields)
                ):
                    diagnostic(
                        "alias_not_applicable", binding.rule_ref, symbol, term.alias_id
                    )
        # Capability diagnostics don't silently drop the user's keyword branch;
        # this object describes collection scope, not a successful match.
        queries.append(
            AnnouncementQuery(
                identity.source,
                symbol,
                identity.market,
                identity.security_type,
                tuple(sorted({b.rule_ref for b, _ in rows})),
                tuple(sorted({i.sha256 for _, i in rows})),
            )
        )
    return result(sorted(queries, key=lambda q: (q.source, q.canonical_symbol)))
