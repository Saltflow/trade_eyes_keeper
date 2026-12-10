"""S3a pure admission, user contract 2026-12-10 (same-round batching).

Stable rule/route keys are caller-authenticated assertions, never derived from
rule_ref, action position, or revision. Input state is JSON data; returned updates
are proposals for a future atomic store transaction, not DB writes or actions.

Scope: keyword matches, offset 0 without fixed notify time, ongoing edge/level
rules. Other schedules/once/report-period filters fail explicitly rather than
being silently executed with different semantics. Routine/A+H classification,
due-batch release, delivery and lifecycle recovery are outside this engine.

One invocation consumes a CLOSED round. New members cannot be appended to an
already frozen round in the supplied snapshot. Waiting groups retain their
original discovery-derived due time; overdue release belongs to S3b.
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from zoneinfo import ZoneInfo

from .announcement_collection import SOURCE_ZONES, CollectedDocument, RuleDocumentMatch
from .announcement_dependencies import AnnouncementRuleBinding
from .announcement_identity import validate_scope
from .announcement_keywords import STAGE_PHRASES, MatchResult, normalize_text
from .announcement_rule_schema import AnnouncementRuleSpec

STATE_VERSION = "announcement-admission-2026-12-10-v1"
SHANGHAI = ZoneInfo("Asia/Shanghai")
# User-approved 24h inclusive eligibility; date-only uses local D+2 exclusively.
EXACT_MAX_AGE = timedelta(hours=24)
TABLES = (
    "observations",
    "versions",
    "occurrences",
    "quotas",
    "cooldowns",
    "batches",
    "rounds",
    "routes",
)
# Explicit transport/tracking vocabulary. Unknown query parameters remain part
# of business identity (e.g. id, file, page, version); never drop arbitrary keys.
URL_TRANSPORT_KEYS = frozenset(
    {"fbclid", "gclid", "msclkid", "_", "cache_bust", "cachebuster"}
)


def _json(value) -> str:
    def default(item):
        if isinstance(item, (date, datetime)):
            return item.isoformat()
        raise TypeError("admission_requires_json_values")

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=default,
    )


def _key(kind: str, *parts) -> str:
    return kind + ":" + hashlib.sha256(_json(parts).encode("utf-8")).hexdigest()


def _time(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError("aware_admission_timestamp_required")
    return value.astimezone(timezone.utc)


def _stamp(value: datetime | str) -> str:
    return _time(value).isoformat(timespec="microseconds")


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def business_url(value: str | None) -> str | None:
    if value is None:
        return None
    parts = urlsplit(value)
    if (
        parts.scheme.lower() not in {"https", "http"}
        or not parts.hostname
        or parts.username
    ):
        raise ValueError("invalid_business_url")
    host = parts.hostname.lower()
    if ":" in host:
        host = "[" + host + "]"
    if parts.port is not None and (parts.scheme.lower(), parts.port) not in {
        ("http", 80),
        ("https", 443),
    }:
        host += f":{parts.port}"
    pairs = sorted(
        (key, val)
        for key, val in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in URL_TRANSPORT_KEYS
        and not key.lower().startswith(("utm_", "x-amz-"))
    )
    return urlunsplit(
        (parts.scheme.lower(), host, parts.path or "/", urlencode(pairs), "")
    )


def business_fingerprint(document: CollectedDocument) -> str:
    """Whitelist projection: raw_json/content_hash are audit only.

    Excludes fetched_at, observed_at, raw_source_time, adapter_*, coverage_*,
    exchange, stock_code, source_sha256, raw source hash and all unlisted fields.
    P1a normalization makes formatting/case/traditional variants non-revisions.
    This metadata fingerprint does not claim to compare unseen PDF body content.
    """
    return _key(
        "business",
        document.document_id,
        normalize_text(document.title).text,
        document.publication_date.isoformat(),
        _stamp(document.published_at) if document.published_at is not None else None,
        business_url(document.url),
        document.source,
    )


def document_event_id(document: CollectedDocument) -> str:
    return _key(
        "event",
        document.source,
        document.canonical_symbol,
        document.document_id,
        business_fingerprint(document),
    )


def observation_key(rule_key: str, event_id: str) -> str:
    return _key("observation", rule_key, event_id)


def occurrence_key(
    rule_key: str, route_key: str, event_id: str, offset: int = 0
) -> str:
    return _key("occurrence", rule_key, route_key, event_id, offset)


def quota_key(rule_key: str, route_key: str, day: date) -> str:
    return _key("quota", rule_key, route_key, day.isoformat())


def action_fingerprint(action: Mapping) -> str:
    """Bind each explicit route to an action; never manufacture a route key."""
    payload = {
        k: v
        for k, v in action.get("payload", {}).items()
        if k not in {"label", "trigger_reason"}
    }
    return _key("action", action["kind"], payload)


@dataclass(frozen=True)
class ActionRoute:
    action_hash: str
    route_key: str


@dataclass(frozen=True)
class AdmissionRule:
    binding: AnnouncementRuleBinding
    rule_key: str | None = None
    routes: tuple[ActionRoute, ...] = ()


@dataclass(frozen=True)
class SeriesEvidence:
    """Optional caller-verified business relation; not a similarity classifier."""

    source: str
    symbol: str
    document_id: str
    series_id: str
    evidence_reference: str
    confirmed: bool = False


@dataclass(frozen=True)
class AdmissionDecision:
    rule_ref: str
    rule_key: str | None
    route_key: str | None
    document_id: str
    document_event_id: str | None
    status: str
    due_at: str | None
    reasons: tuple[str, ...]
    occurrence_key: str | None
    first_seen: str | None
    batch_id: str | None = None
    business_fingerprint: str | None = None
    raw_content_hash: str | None = None
    match: MatchResult | None = None
    cooldown_key: str | None = None
    cooldown_until: str | None = None
    series_evidence_reference: str | None = None


@dataclass(frozen=True)
class AdmissionDiagnostic:
    code: str
    rule_ref: str = ""
    document_id: str = ""
    detail: str = ""


@dataclass(frozen=True)
class StateUpdates:
    base_hash: str
    canonical_json: str

    def to_dict(self) -> dict:
        return json.loads(self.canonical_json)


@dataclass(frozen=True)
class AdmissionResult:
    decisions: tuple[AdmissionDecision, ...]
    state_updates: StateUpdates
    diagnostics: tuple[AdmissionDiagnostic, ...]

    def to_dict(self) -> dict:
        return json.loads(
            _json(
                {
                    "decisions": [asdict(d) for d in self.decisions],
                    "state_updates": self.state_updates.to_dict(),
                    "base_state_hash": self.state_updates.base_hash,
                    "diagnostics": [asdict(d) for d in self.diagnostics],
                }
            )
        )


def empty_state() -> dict:
    return {"version": STATE_VERSION, **{name: {} for name in TABLES}}


def _state(value: Mapping | None) -> dict:
    if value is None:
        return empty_state()
    if not isinstance(value, Mapping) or value.get("version") != STATE_VERSION:
        raise ValueError("invalid_admission_state_version")
    if set(value) != {"version", *TABLES} or any(
        not isinstance(value[t], dict) for t in TABLES
    ):
        raise ValueError("invalid_admission_state_tables")
    result = json.loads(_json(value))
    for table in TABLES:
        if any(
            not isinstance(k, str) or not isinstance(v, dict)
            for k, v in result[table].items()
        ):
            raise ValueError("invalid_admission_state_record")
    return result


def apply_state_updates(state: Mapping | None, updates: StateUpdates) -> dict:
    """Pure merge for replay/tests; stale snapshots cannot apply a proposal.

    Future persistence must atomically compare this base hash and apply the
    ENTIRE update set. This helper provides no concurrency or DB guarantee.
    """
    result = _state(state)
    if _key("state", result) != updates.base_hash:
        raise ValueError("stale_admission_state_snapshot")
    changes = updates.to_dict()
    if set(changes) != set(TABLES):
        raise ValueError("invalid_admission_updates")
    for table in TABLES:
        result[table].update(changes[table])
    return _state(result)


def _validate_rule(rule: AdmissionRule, state: dict) -> None:
    if not _text(rule.rule_key):
        raise ValueError("stable_rule_key_required")
    binding = rule.binding
    if not _text(binding.rule_ref) or not isinstance(
        binding.spec, AnnouncementRuleSpec
    ):
        raise ValueError("validated_rule_binding_required")
    if binding.state != "active":
        raise ValueError("rule_not_active")
    validate_scope(binding.identities)
    if (
        binding.identities.identity_status != "confirmed"
        or binding.identities.rule_hash != binding.spec.sha256
    ):
        raise ValueError("confirmed_identity_for_current_spec_required")
    spec = binding.spec.to_dict()
    event = spec["event"]
    if (
        event["day_offsets"] != [0]
        or event.get("notify_at") is not None
        or event.get("offset_times")
        or event.get("report_period") is not None
        or spec["match_policy"] == "once"
    ):
        raise ValueError("unsupported_s3a_schedule_or_once_or_report_period")
    hashes = {action_fingerprint(action) for action in spec["actions"]}
    if not rule.routes or any(
        not isinstance(r, ActionRoute) or not _text(r.route_key) for r in rule.routes
    ):
        raise ValueError("authenticated_action_routes_required")
    if (
        len({r.action_hash for r in rule.routes}) != len(rule.routes)
        or len({r.route_key for r in rule.routes}) != len(rule.routes)
        or {r.action_hash for r in rule.routes} != hashes
    ):
        raise ValueError("action_route_mapping_conflict")
    for route in rule.routes:
        existing = state["routes"].get(_key("route", rule.rule_key, route.route_key))
        if existing is not None and existing.get("action_hash") != route.action_hash:
            raise ValueError("persisted_action_route_conflict")


def _match_document(
    rule: AdmissionRule, match: RuleDocumentMatch, document: CollectedDocument
) -> None:
    binding = rule.binding
    identities = {i.canonical_symbol: i for i in binding.identities.identities}
    identity = identities.get(document.canonical_symbol)
    if (
        identity is None
        or match.identity_hash != identity.sha256
        or identity.sha256 not in document.identity_hashes
        or identity.source != document.source
    ):
        raise ValueError("document_confirmed_identity_mismatch")
    if (
        binding.spec.symbols is not None
        and document.canonical_symbol not in binding.spec.symbols
    ):
        raise ValueError("document_outside_rule_scope")
    # Coverage describes the query, not the validity of an individually verified
    # document. Partial/unavailable sources can still return usable documents.
    if document.coverage not in {"complete", "incomplete", "unavailable"}:
        raise ValueError("invalid_document_coverage")
    if document.source not in SOURCE_ZONES or not document.document_id:
        raise ValueError("invalid_document_source_or_id")
    if isinstance(document.publication_date, datetime) or not isinstance(
        document.publication_date, date
    ):
        raise TypeError("invalid_publication_date")
    if document.time_precision not in {
        "date",
        "timestamp",
        "minute",
        "second",
        "microsecond",
    }:
        raise ValueError("unsupported_time_precision")
    if (document.time_precision == "date") != (document.published_at is None):
        raise ValueError("document_precision_conflict")
    selected, actual = binding.spec.selection, match.result
    if (
        selected.normalization_version,
        selected.synonyms_version,
        selected.catalog_hash,
        selected.alias_locks,
    ) != (
        actual.normalization_version,
        actual.synonyms_version,
        actual.catalog_hash,
        actual.alias_locks,
    ):
        raise ValueError("frozen_keyword_selection_mismatch")
    if actual.matched != bool(actual.evidence) or (
        actual.matched and not actual.field_available
    ):
        raise ValueError("invalid_match_evidence")
    if actual.field_available:
        if actual.field not in {"title", "primaryDocDescription"}:
            raise ValueError("unsupported_match_field")
        if actual.field not in binding.spec.to_dict()["event"]["keyword_fields"]:
            raise ValueError("match_field_outside_frozen_selection")
        allowed = {
            (term.keyword, term.phrase, term.alias_id, term.alias_hash)
            for term in selected.terms
            if (not term.markets or identity.market in term.markets)
            and (not term.fields or actual.field in term.fields)
        }
        raw = (
            document.title
            if actual.field == "title"
            else json.loads(document.raw_json).get("primaryDocDescription")
        )
        if raw != actual.raw_text:
            raise ValueError("match_text_document_mismatch")
        for evidence in actual.evidence:
            if (
                evidence.keyword,
                evidence.phrase,
                evidence.alias_id,
                evidence.alias_hash,
            ) not in allowed:
                raise ValueError("match_term_outside_frozen_selection")
            if (
                evidence.raw_start < 0
                or evidence.raw_start >= evidence.raw_end
                or evidence.raw_end > len(raw)
                or evidence.field != actual.field
                or raw[evidence.raw_start : evidence.raw_end] != evidence.raw_fragment
            ):
                raise ValueError("match_fragment_mismatch")


def _eligibility(
    document: CollectedDocument, first_seen: datetime
) -> tuple[str | None, str | None, bool]:
    if document.published_at is not None:
        published = _time(document.published_at)
        if first_seen < published:
            return "rejected", "future_publication_time", False
        if first_seen > published + EXACT_MAX_AGE:
            return "expired", "exact_24h_exceeded", False
        return (
            None,
            None,
            published.astimezone(SHANGHAI).date()
            == first_seen.astimezone(SHANGHAI).date(),
        )
    zone = ZoneInfo(SOURCE_ZONES[document.source])
    day = document.publication_date
    if first_seen.astimezone(zone).date() < day:
        return "rejected", "future_publication_date", False
    deadline = datetime.combine(day + timedelta(days=2), time.min, tzinfo=zone)
    if first_seen >= deadline:
        return "expired", "source_D_plus_2_deadline", False
    return None, None, first_seen.astimezone(zone).date() == day


def _digest(first_seen: datetime) -> str:
    day = first_seen.astimezone(SHANGHAI).date() + timedelta(days=1)
    return _stamp(datetime.combine(day, time(9, 50), tzinfo=SHANGHAI))


def admit_announcements(
    documents: Sequence[CollectedDocument],
    matches: Sequence[RuleDocumentMatch],
    rules: Sequence[AdmissionRule],
    *,
    slot_at: datetime,
    state: Mapping | None = None,
    round_key: str | None = None,
    series_evidence: Sequence[SeriesEvidence] = (),
) -> AdmissionResult:
    """Return per-document/route decisions and atomic state update proposals.

    Observations are stable rule+event scoped (not revision/route scoped).
    Occurrence, quota, cooldown and batch keys include stable rule AND route.
    No-match rows retain first_seen but never take quota or create occurrences.
    Cooldown-suppressed occurrences are terminal so expiry never replays them.
    """
    now = _time(slot_at)
    round_id = _stamp(now) if round_key is None else round_key
    if not _text(round_id):
        raise ValueError("nonempty_round_key_required")
    original = _state(state)
    work = deepcopy(original)
    decisions, diagnostics = [], []
    by_ref, errors = {}, {}
    stable_refs = {}
    for rule in rules:
        ref = rule.binding.rule_ref
        if ref in by_ref and by_ref[ref] != rule:
            errors[ref] = "conflicting_rule_ref"
        by_ref[ref] = rule
        if _text(rule.rule_key):
            previous = stable_refs.get(rule.rule_key)
            if previous is not None and previous != ref:
                errors[ref] = errors[previous] = "conflicting_stable_rule_key"
            stable_refs[rule.rule_key] = ref
        try:
            _validate_rule(rule, original)
        except (ValueError, TypeError, KeyError) as exc:
            errors[ref] = str(exc)
    for ref, reason in sorted(errors.items()):
        diagnostics.append(AdmissionDiagnostic(reason, ref))

    doc_index, doc_conflicts = {}, set()
    for document in documents:
        key = (
            document.source,
            document.canonical_symbol,
            document.document_id,
            document.content_hash,
        )
        if key in doc_index and doc_index[key] != document:
            doc_conflicts.add(key)
        doc_index[key] = document
    proofs = {}
    for proof in series_evidence:
        key = (proof.source, proof.symbol, proof.document_id)
        if (
            not proof.confirmed
            or not _text(proof.series_id)
            or not _text(proof.evidence_reference)
        ):
            raise ValueError("confirmed_series_evidence_required")
        if key in proofs and proofs[key] != proof:
            raise ValueError("conflicting_series_evidence")
        proofs[key] = proof

    # Input iteration order does not select a different daily batch or cooldown winner.
    ordered = sorted(
        matches,
        key=lambda m: (
            m.rule_ref,
            m.source,
            m.canonical_symbol,
            m.document_id,
            m.content_hash,
        ),
    )
    pending, visited = [], set()
    for match in ordered:
        rule = by_ref.get(match.rule_ref)
        key = (
            match.source,
            match.canonical_symbol,
            match.document_id,
            match.content_hash,
        )
        document = doc_index.get(key)
        error = errors.get(match.rule_ref)
        if rule is None:
            error = "admission_rule_missing"
        elif key in doc_conflicts:
            error = "conflicting_document_input"
        elif document is None:
            error = "matched_document_missing"
        if not error:
            try:
                _match_document(rule, match, document)
                fingerprint = business_fingerprint(document)
                event_id = document_event_id(document)
            except (ValueError, TypeError, KeyError) as exc:
                error = str(exc)
        if error:
            decisions.append(
                AdmissionDecision(
                    match.rule_ref,
                    rule.rule_key if rule else None,
                    None,
                    match.document_id,
                    None,
                    "rejected",
                    None,
                    (error,),
                    None,
                    None,
                    raw_content_hash=match.content_hash,
                    match=match.result,
                )
            )
            diagnostics.append(
                AdmissionDiagnostic(error, match.rule_ref, match.document_id)
            )
            continue
        obs_key = observation_key(rule.rule_key, event_id)
        if document.coverage != "complete" or document.error:
            diagnostics.append(
                AdmissionDiagnostic(
                    "source_coverage_incomplete",
                    match.rule_ref,
                    document.document_id,
                    document.error or document.coverage,
                )
            )
        observation = work["observations"].get(obs_key)
        if observation is not None and "first_seen" not in observation:
            raise ValueError("state_first_seen_missing")
        first = _time(observation["first_seen"]) if observation is not None else now
        if first > now:
            raise ValueError("state_first_seen_after_round")
        stages = tuple(
            sorted(
                code
                for phrase, code, _ in STAGE_PHRASES
                if normalize_text(phrase).text in normalize_text(document.title).text
            )
        )
        version_key = _key(
            "versions",
            rule.rule_key,
            document.source,
            document.canonical_symbol,
            document.document_id,
        )
        history = work["versions"].get(version_key, {"fingerprints": {}})
        revision = bool(
            history["fingerprints"] and fingerprint not in history["fingerprints"]
        )
        stage_changed = revision and any(
            tuple(item["stages"]) != stages for item in history["fingerprints"].values()
        )
        history = deepcopy(history)
        history["fingerprints"].setdefault(
            fingerprint, {"stages": list(stages), "event_id": event_id}
        )
        work["versions"][version_key] = history
        work["observations"][obs_key] = {
            "rule_key": rule.rule_key,
            "event_id": event_id,
            "first_seen": _stamp(first),
            "business_fingerprint": fingerprint,
            "raw_hashes": sorted(
                set((observation or {}).get("raw_hashes", [])) | {match.content_hash}
            ),
        }
        rejected, time_reason, same_day = _eligibility(document, first)
        for route in sorted(rule.routes, key=lambda r: r.route_key):
            occurrence = occurrence_key(rule.rule_key, route.route_key, event_id)
            decision = AdmissionDecision(
                match.rule_ref,
                rule.rule_key,
                route.route_key,
                document.document_id,
                event_id,
                "rejected",
                None,
                (),
                occurrence,
                _stamp(first),
                business_fingerprint=fingerprint,
                raw_content_hash=match.content_hash,
                match=match.result,
            )
            if occurrence in visited:
                decisions.append(
                    replace(
                        decision, status="suppressed", reasons=("duplicate_in_input",)
                    )
                )
                continue
            visited.add(occurrence)
            if occurrence in work["occurrences"]:
                decisions.append(
                    replace(
                        decision, status="suppressed", reasons=("duplicate_occurrence",)
                    )
                )
                continue
            if rejected:
                decisions.append(
                    replace(decision, status=rejected, reasons=(time_reason,))
                )
                diagnostics.append(
                    AdmissionDiagnostic(
                        time_reason, match.rule_ref, document.document_id
                    )
                )
                continue
            if not match.result.matched:
                decisions.append(replace(decision, reasons=("keyword_not_matched",)))
                continue
            if (
                _key("round", rule.rule_key, route.route_key, round_id)
                in original["rounds"]
            ):
                decisions.append(replace(decision, reasons=("round_already_frozen",)))
                continue
            scope = sorted(
                {normalize_text(e.keyword).text for e in match.result.evidence}
            )
            proof = proofs.get(
                (document.source, document.canonical_symbol, document.document_id)
            )
            # US form labels do not prove a repeat series: description matches
            # need explicit series evidence; generic 8-K titles cannot suppress.
            has_series = proof is not None or (
                match.result.field == "title" and bool(document.title.strip())
            )
            relation = (
                ("confirmed_series", proof.series_id)
                if proof
                else ("exact_normalized_title", normalize_text(document.title).text)
            )
            cooldown_key = _key(
                "cooldown",
                rule.rule_key,
                route.route_key,
                document.canonical_symbol,
                scope,
                relation,
            )
            cooldown = work["cooldowns"].get(cooldown_key)
            seconds = rule.binding.spec.to_dict()["event"]["series_cooldown_seconds"]
            active_cooldown = (
                has_series
                and seconds > 0
                and cooldown is not None
                and now < _time(cooldown["until"])
            )
            new_stage = bool(cooldown and list(stages) not in cooldown["seen_stages"])
            if active_cooldown and not revision and not (proof and new_stage):
                suppressed = replace(
                    decision,
                    status="suppressed",
                    reasons=("series_cooldown",),
                    cooldown_key=cooldown_key,
                    cooldown_until=cooldown["until"],
                    series_evidence_reference=cooldown["evidence_reference"],
                )
                decisions.append(suppressed)
                work["occurrences"][occurrence] = {
                    "status": "suppressed",
                    "reason": "series_cooldown",
                    "rule_key": rule.rule_key,
                    "route_key": route.route_key,
                    "event_id": event_id,
                    "day_offset": 0,
                    "batch_id": None,
                    "cooldown_key": cooldown_key,
                    "cooldown_until": cooldown["until"],
                }
                continue
            reasons = []
            if not has_series:
                reasons.append("no_proven_series")
            if revision:
                reasons.append("business_fingerprint_revision")
            if stage_changed or (proof and new_stage):
                reasons.append("stage_changed")
            if active_cooldown:
                reasons.append("revision_or_stage_bypasses_cooldown")
            if seconds > 0 and has_series:
                if not active_cooldown:
                    cooldown = {
                        "rule_key": rule.rule_key,
                        "route_key": route.route_key,
                        "canonical_symbol": document.canonical_symbol,
                        "first_event_id": event_id,
                        "matched_alias_ids": list(match.result.matched_alias_ids),
                        "started_at": _stamp(now),
                        "until": _stamp(now + timedelta(seconds=seconds)),
                        "seen_stages": [],
                        "relation": list(relation),
                        "match_scope": scope,
                        "evidence_reference": proof.evidence_reference
                        if proof
                        else "exact_title_equality",
                    }
                else:
                    cooldown = deepcopy(cooldown)
                if list(stages) not in cooldown["seen_stages"]:
                    cooldown["seen_stages"].append(list(stages))
                work["cooldowns"][cooldown_key] = cooldown
                decision = replace(
                    decision,
                    cooldown_key=cooldown_key,
                    cooldown_until=cooldown["until"],
                    series_evidence_reference=cooldown["evidence_reference"],
                )
            quota = quota_key(
                rule.rule_key, route.route_key, now.astimezone(SHANGHAI).date()
            )
            occupied = quota in original["quotas"]
            if (
                not same_day
                or first.astimezone(SHANGHAI).date() != now.astimezone(SHANGHAI).date()
            ):
                status, due = "waiting", _digest(first)
                reasons.append("late_or_delayed_admission")
            elif occupied:
                status, due = "waiting", _digest(first)
                reasons.append("daily_quota_occupied")
            else:
                status, due = "immediate", _stamp(now)
                reasons.append("same_day_first_batch")
            decision = replace(
                decision, status=status, due_at=due, reasons=tuple(reasons)
            )
            pending.append((len(decisions), rule, route, document, decision, quota))
            decisions.append(decision)

    groups = {}
    for item in pending:
        decision = item[4]
        group = (
            decision.rule_key,
            decision.route_key,
            decision.status,
            decision.due_at,
        )
        groups.setdefault(group, []).append(item)
    for group, members in sorted(groups.items()):
        rule_key, route_key, status, due = group
        batch_id = _key(
            "batch",
            rule_key,
            route_key,
            round_id,
            status,
            due,
            sorted(item[4].occurrence_key for item in members),
        )
        records = []
        for index, rule, route, document, decision, quota in members:
            decision = replace(decision, batch_id=batch_id)
            decisions[index] = decision
            records.append({"decision": asdict(decision), "document": asdict(document)})
            work["occurrences"][decision.occurrence_key] = {
                "status": status,
                "event_id": decision.document_event_id,
                "rule_key": rule_key,
                "route_key": route_key,
                "day_offset": 0,
                "batch_id": batch_id,
            }
            work["routes"][_key("route", rule_key, route_key)] = {
                "action_hash": route.action_hash
            }
        work["batches"][batch_id] = {
            "rule_key": rule_key,
            "route_key": route_key,
            "round_key": round_id,
            "status": status,
            "due_at": due,
            "members": records,
        }
        round_state = work["rounds"].setdefault(
            _key("round", rule_key, route_key, round_id), {"batch_ids": []}
        )
        round_state["batch_ids"].append(batch_id)
        if status == "immediate":
            work["quotas"][members[0][5]] = {
                "batch_id": batch_id,
                "round_key": round_id,
                "rule_key": rule_key,
                "route_key": route_key,
                "day": now.astimezone(SHANGHAI).date().isoformat(),
            }
    # JSON detaches every nested input and serializes evidence timestamps.
    work = json.loads(_json(work))
    changes = {
        table: {
            key: value
            for key, value in work[table].items()
            if original[table].get(key) != value
        }
        for table in TABLES
    }
    return AdmissionResult(
        tuple(decisions),
        StateUpdates(_key("state", original), _json(changes)),
        tuple(diagnostics),
    )
