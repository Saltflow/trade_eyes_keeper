"""S2 injected collection orchestration, without network/DB/runtime integration.

fetch(codes, start, end) returns {symbol: {available: bool, items: list, ...}}.
start/end are inclusive source-local dates. fetch can also be a source->callback
mapping. None never instantiates a provider. Counts are logical callback calls,
NOT HTTP requests, retries or rate-limit enforcement (those belong to S2b).

This is lexical matching, not admission: no age/routine/A+H/cooldown evaluation,
occurrences or actions. first_seen is the requested slot, as specified for S2;
it is not a durable earliest-observation claim. S3 owns persistent admission.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

from zoneinfo import ZoneInfo

from .announcement_dependencies import (
    AnnouncementQuery,
    AnnouncementRuleBinding,
    plan_announcement_dependencies,
)
from .announcement_keywords import MatchResult, match_announcement
from .announcement_rule_schema import AnnouncementRuleSpec, canonical_symbol

SOURCE_ZONES = {
    "cninfo": "Asia/Shanghai",
    "sse": "Asia/Shanghai",
    "hkex": "Asia/Hong_Kong",
    "sgx": "Asia/Singapore",
    "sec": "America/New_York",
}
Fetch = Callable[[list[str], date, date], Mapping]


def _serial(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError("unsupported_collection_value")


def _json(value) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=_serial,
    )


def _hash(value) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _aware(value: datetime) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError("aware_collection_timestamp_required")
    return value


def source_window(source: str, observed_at: datetime) -> tuple[date, date]:
    """Design 6.2: local today/yesterday UNION absolute previous 24h dates."""
    zone = ZoneInfo(SOURCE_ZONES[source])
    stamp = _aware(observed_at).astimezone(timezone.utc)
    end = stamp.astimezone(zone).date()
    absolute_start = (stamp - timedelta(hours=24)).astimezone(zone).date()
    return min(end - timedelta(days=1), absolute_start), end


def _date(value) -> date:
    if isinstance(value, datetime):
        raise TypeError("date_field_requires_date_precision")
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError("invalid_publication_date")
    return date.fromisoformat(value)


@dataclass(frozen=True)
class CollectionDiagnostic:
    code: str
    source: str = ""
    symbol: str = ""
    rule_ref: str = ""
    detail: str = ""
    row_index: int | None = None
    row_hash: str | None = None


@dataclass(frozen=True)
class FetchCall:
    source: str
    codes: tuple[str, ...]
    start: date
    end: date
    attempted_at: datetime


@dataclass(frozen=True)
class ObjectCoverage:
    source: str
    canonical_symbol: str
    start: date
    end: date
    status: str
    available: bool | None
    error: str | None
    items_valid: int
    items_invalid: int
    metadata_json: str


@dataclass(frozen=True)
class CollectedDocument:
    canonical_symbol: str
    source: str
    title: str
    publication_date: date
    published_at: datetime | None
    time_precision: str
    url: str | None
    document_id: str
    id_basis: str
    content_hash: str
    identity_hashes: tuple[str, ...]
    first_seen: datetime
    coverage: str
    error: str | None
    raw_json: str
    matched_rule_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class RuleDocumentMatch:
    rule_ref: str
    source: str
    canonical_symbol: str
    document_id: str
    content_hash: str
    identity_hash: str
    result: MatchResult


@dataclass(frozen=True)
class CollectionResult:
    queries: tuple[AnnouncementQuery, ...]
    documents: tuple[CollectedDocument, ...]
    matches: tuple[RuleDocumentMatch, ...]
    diagnostics: tuple[CollectionDiagnostic, ...]
    coverage: tuple[ObjectCoverage, ...]
    fetch_calls: tuple[FetchCall, ...]
    sources: tuple[str, ...]

    @property
    def fetch_call_count(self) -> int:
        return len(self.fetch_calls)

    @property
    def per_rule_matches(self) -> dict[str, tuple[RuleDocumentMatch, ...]]:
        refs = sorted({ref for query in self.queries for ref in query.rule_refs})
        return {
            ref: tuple(row for row in self.matches if row.rule_ref == ref)
            for ref in refs
        }

    def to_dict(self) -> dict:
        data = asdict(self)
        data["queries"] = [query.to_dict() for query in self.queries]
        data["fetch_call_count"] = self.fetch_call_count
        data["per_rule_matches"] = {
            ref: [asdict(row) for row in rows]
            for ref, rows in self.per_rule_matches.items()
        }
        return json.loads(_json(data))


def _document(
    row: Mapping, query: AnnouncementQuery, slot_at: datetime
) -> CollectedDocument:
    if not isinstance(row, Mapping):
        raise TypeError("announcement_row_must_be_object")
    for field in ("symbol", "stock_code", "canonical_symbol"):
        if field in row and canonical_symbol(row[field]) != query.canonical_symbol:
            raise ValueError("row_security_identity_conflict")
    if row.get("exchange") is not None and row["exchange"] != query.source:
        raise ValueError("row_exchange_conflict")
    if row.get("source") in SOURCE_ZONES and row["source"] != query.source:
        raise ValueError("row_source_conflict")
    title = row.get("title", "")
    for field in ("category", "type", "form", "primaryDocDescription"):
        if row.get(field) is not None and not isinstance(row[field], str):
            raise ValueError(f"invalid_text_field:{field}")
    if not isinstance(title, str) or (
        not title.strip()
        and not (
            query.market == "US"
            and isinstance(row.get("primaryDocDescription"), str)
            and row["primaryDocDescription"].strip()
        )
    ):
        raise ValueError("title_unavailable")
    published = row.get("published_at")
    if published is not None:
        if isinstance(published, str):
            published = datetime.fromisoformat(published.replace("Z", "+00:00"))
        published = _aware(published)
    raw_date = row.get("publication_date", row.get("date"))
    if raw_date is None and published is None:
        raise ValueError("publication_time_unavailable")
    day = (
        _date(raw_date)
        if raw_date is not None
        else published.astimezone(ZoneInfo(SOURCE_ZONES[query.source])).date()
    )
    precision = row.get("time_precision", "timestamp" if published else "date")
    if precision not in {"date", "timestamp", "minute", "second", "microsecond"}:
        raise ValueError("unsupported_time_precision")
    if (precision == "date") != (published is None):
        raise ValueError("publication_precision_conflict")
    url = row.get("url", row.get("source_url"))
    stable_url = None
    if url is not None:
        if not isinstance(url, str):
            raise ValueError("invalid_document_url")
        parts = urlsplit(url)
        if (
            parts.scheme.lower() not in {"http", "https"}
            or not parts.hostname
            or parts.username
        ):
            raise ValueError("invalid_document_url")
        # Drop only fragments; preserve path/query distinctions and signatures.
        stable_url = urlunsplit(
            (parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, "")
        )
    identifier = next(
        (
            row[k]
            for k in ("document_id", "announcement_id", "id")
            if row.get(k) is not None
        ),
        None,
    )
    basis = "source_id"
    if identifier is not None:
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("invalid_document_id")
        identifier = identifier.strip()
    elif stable_url:
        identifier, basis = "url-sha256:" + _hash(stable_url), "url_fingerprint"
    else:
        raise ValueError("document_identity_unavailable")
    raw_json = _json(dict(row))
    return CollectedDocument(
        query.canonical_symbol,
        query.source,
        title,
        day,
        published,
        precision,
        url,
        identifier,
        basis,
        _hash(dict(row)),
        query.identity_hashes,
        slot_at,
        "incomplete",
        None,
        raw_json,
    )


def _status(status, query, start, end, diagnostic):
    """Keep usable items even with malformed availability/partial coverage."""
    source, symbol = query.source, query.canonical_symbol
    if not isinstance(status, Mapping):
        diagnostic("invalid_status", source, symbol)
        return [], None, "unavailable", "invalid_status", "{}"
    available = status.get("available")
    if type(available) is not bool:
        available = None
        diagnostic("invalid_status_available", source, symbol)
    error = status.get("error")
    if error is not None and not isinstance(error, str):
        diagnostic("invalid_status_error", source, symbol)
        error = "invalid_status_error"
    items = status.get("items")
    if not isinstance(items, list):
        diagnostic("invalid_status_items", source, symbol)
        items, error = [], error or "invalid_status_items"
    reported_source = status.get("source", source)
    if reported_source not in (source, "official_disclosures"):
        diagnostic("status_source_conflict", source, symbol)
        items, available, error = [], False, "status_source_conflict"
    complete = status.get("coverage_status") in ("complete", "complete_empty")
    if items and (
        status.get("coverage_status") == "complete_empty"
        or status.get("status") == "complete_empty"
    ):
        diagnostic("complete_empty_with_items", source, symbol)
        complete = False
    if status.get("status") not in (
        None,
        "available",
        "ok",
        "complete",
        "complete_empty",
        "incomplete",
        "unavailable",
        "error",
    ):
        diagnostic("invalid_status_label", source, symbol)
        complete = False
    if status.get("coverage_status") not in (
        None,
        "complete",
        "complete_empty",
        "incomplete",
        "unavailable",
    ):
        diagnostic("invalid_coverage_status", source, symbol)
        complete = False
    if (
        status.get("pagination_complete") is False
        or status.get("complete") is False
        or status.get("status") in ("incomplete", "unavailable", "error")
    ):
        complete = False
    try:
        bounds_cover = (
            _date(status.get("coverage_start")) <= start
            and _date(status.get("coverage_end")) >= end
        )
    except (ValueError, TypeError):
        bounds_cover = False
    if not bounds_cover:
        diagnostic("coverage_window_unproven", source, symbol)
    coverage = (
        "complete"
        if complete and bounds_cover and available is True and not error
        else "unavailable"
        if available is False or status.get("coverage_status") == "unavailable"
        else "incomplete"
    )
    if coverage != "complete":
        diagnostic(
            "source_" + coverage,
            source,
            symbol,
            detail=error or "coverage_not_proven_complete",
        )
    metadata = {key: value for key, value in status.items() if key != "items"}
    try:
        metadata_json = _json(metadata)
    except (ValueError, TypeError):
        metadata_json = "{}"
        diagnostic("invalid_status_metadata", source, symbol)
        coverage = "unavailable" if available is False else "incomplete"
    return items, available, coverage, error, metadata_json


def collect_announcements(
    config: Mapping,
    rules: Sequence[AnnouncementRuleBinding],
    *,
    slot_at: datetime,
    fetch: Fetch | Mapping[str, Fetch] | None = None,
    clock: Callable[[], datetime] | None = None,
    markets: Sequence[str] | None = None,
) -> CollectionResult:
    """Plan first, fetch once per source, isolate status/row failures, match only.

    A clock supplies the single round observation used for source date windows;
    absent a clock, slot_at is used deterministically. Empty plans don't call it.
    Callback exceptions are diagnosed, never retried. complete coverage requires
    explicit coverage_status=complete plus covering bounds; available=True alone
    cannot prove pagination completion or turn missing coverage into empty success.
    """
    _aware(slot_at)
    rules = tuple(rules)
    plan = plan_announcement_dependencies(
        config, rules, slot_at=slot_at, markets=markets
    )
    diagnostics = [
        CollectionDiagnostic(
            d.code, symbol=d.symbol, rule_ref=d.rule_ref, detail=d.detail
        )
        for d in plan.diagnostics
    ]
    documents, matches, coverage, calls = [], [], [], []

    def diagnostic(
        code,
        source="",
        symbol="",
        *,
        rule_ref="",
        detail="",
        row_index=None,
        row_hash=None,
    ):
        diagnostics.append(
            CollectionDiagnostic(
                code,
                source,
                symbol,
                rule_ref=rule_ref,
                detail=detail,
                row_index=row_index,
                row_hash=row_hash,
            )
        )

    def result():
        return CollectionResult(
            plan.queries,
            tuple(documents),
            tuple(matches),
            tuple(diagnostics),
            tuple(coverage),
            tuple(calls),
            plan.sources,
        )

    if not plan.queries:
        return result()
    observed_at = _aware(clock() if clock else slot_at)
    by_ref = {
        binding.rule_ref: binding
        for binding in rules
        if binding.state == "active" and isinstance(binding.spec, AnnouncementRuleSpec)
    }
    groups = defaultdict(list)
    for query in plan.queries:
        groups[query.source].append(query)
    for source, queries in sorted(groups.items()):
        start, end = source_window(source, observed_at)
        codes = sorted({q.canonical_symbol for q in queries})
        callback = fetch.get(source) if isinstance(fetch, Mapping) else fetch
        failure = None
        response = {}
        if not callable(callback):
            failure = "fetch_not_configured"
        else:
            calls.append(FetchCall(source, tuple(codes), start, end, observed_at))
            try:
                response = callback(list(codes), start, end)
                if not isinstance(response, Mapping):
                    failure, response = "invalid_fetch_response", {}
            except Exception as exc:  # noqa: BLE001 - injected source failure isolation
                failure = "fetch_failed"
                diagnostic(failure, source, detail=f"{type(exc).__name__}: {exc}")
        if failure:
            diagnostic(failure, source)
        statuses = {}
        conflicts = set()
        for raw_code, status in response.items():
            try:
                code = canonical_symbol(raw_code)
            except (ValueError, TypeError):
                diagnostic("invalid_response_symbol", source)
                continue
            if code not in codes:
                diagnostic("unrequested_response_symbol", source, code)
                continue
            if code in statuses:
                conflicts.add(code)
                diagnostic("duplicate_response_symbol", source, code)
            statuses[code] = status
        for query in queries:
            code = query.canonical_symbol
            if failure or code not in statuses or code in conflicts:
                reason = failure or (
                    "conflicting_status" if code in conflicts else "missing_status"
                )
                diagnostic(reason, source, code)
                coverage.append(
                    ObjectCoverage(
                        source,
                        code,
                        start,
                        end,
                        "unavailable",
                        False,
                        reason,
                        0,
                        0,
                        "{}",
                    )
                )
                continue
            rows, available, state, error, metadata = _status(
                statuses[code], query, start, end, diagnostic
            )
            valid, invalid = [], 0
            seen, versions = set(), defaultdict(set)
            for index, row in enumerate(rows):
                try:
                    document = _document(row, query, slot_at)
                except (ValueError, TypeError, KeyError, OverflowError) as exc:
                    invalid += 1
                    try:
                        row_hash = _hash(row)
                    except (ValueError, TypeError):
                        row_hash = None
                    diagnostic(
                        "invalid_document",
                        source,
                        code,
                        detail=str(exc),
                        row_index=index,
                        row_hash=row_hash,
                    )
                    continue
                key = (document.document_id, document.content_hash)
                if key in seen:
                    diagnostic("duplicate_document", source, code, row_index=index)
                    continue
                seen.add(key)
                versions[document.document_id].add(document.content_hash)
                if len(versions[document.document_id]) > 1:
                    diagnostic(
                        "document_revision_conflict", source, code, row_index=index
                    )
                    state = "unavailable" if available is False else "incomplete"
                if not start <= document.publication_date <= end:
                    diagnostic(
                        "document_outside_query_window", source, code, row_index=index
                    )
                    state = "unavailable" if available is False else "incomplete"
                if (
                    document.published_at is not None
                    and document.published_at.astimezone(
                        ZoneInfo(SOURCE_ZONES[source])
                    ).date()
                    != document.publication_date
                ):
                    diagnostic(
                        "publication_date_timestamp_disagree",
                        source,
                        code,
                        row_index=index,
                    )
                valid.append(document)
            if invalid:
                state = "unavailable" if available is False else "incomplete"
            if state == "complete" and not valid:
                state = "complete_empty"
            coverage.append(
                ObjectCoverage(
                    source,
                    code,
                    start,
                    end,
                    state,
                    available,
                    error,
                    len(valid),
                    invalid,
                    metadata,
                )
            )
            for document in valid:
                row = json.loads(document.raw_json)
                matched_refs = []
                for ref in query.rule_refs:
                    binding = by_ref[ref]
                    fields = binding.spec.to_dict()["event"]["keyword_fields"]
                    field = (
                        "primaryDocDescription"
                        if query.market == "US" and "primaryDocDescription" in fields
                        else "title"
                    )
                    title_selected = query.market == "US" or "title" in fields
                    if not title_selected:
                        diagnostic(
                            "keyword_field_unavailable",
                            source,
                            code,
                            rule_ref=ref,
                            detail="title_not_selected",
                        )
                    match = match_announcement(
                        binding.spec.selection,
                        market=query.market,
                        title=document.title if title_selected else None,
                        category=row.get("category", row.get("type")),
                        primary_doc_description=row.get("primaryDocDescription"),
                        form=row.get("form", row.get("type")),
                        field=field,
                    )
                    identity = next(
                        i
                        for i in binding.identities.identities
                        if i.canonical_symbol == code
                    )
                    matches.append(
                        RuleDocumentMatch(
                            ref,
                            source,
                            code,
                            document.document_id,
                            document.content_hash,
                            identity.sha256,
                            match,
                        )
                    )
                    if match.matched:
                        matched_refs.append(ref)
                documents.append(
                    replace(
                        document,
                        coverage=state,
                        error=error,
                        matched_rule_refs=tuple(matched_refs),
                    )
                )
    return result()
