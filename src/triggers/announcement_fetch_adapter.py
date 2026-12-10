"""S2b bridge to an explicitly supplied AnnouncementFetcher strict API.

No provider construction, DB, runtime or outbound report integration. Use
collect_with_fetcher with a factory for lazy construction after a nonempty S1
plan, or make_fetch with an existing fetcher and planner queries. Counts are
strict-method calls, NOT HTTP requests/rate limits (S2c).

Coverage contract: strict fetch checks pagination internally. available=True
alone is insufficient: covering bounds, valid source/schema/rows, no error and
no explicit truncation signal are all required. Raw statuses and rejected rows
remain in adapter metadata; valid rows from partial responses remain usable.
"""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from typing import Callable, Mapping, Protocol, Sequence

from zoneinfo import ZoneInfo

from .announcement_collection import (
    SOURCE_ZONES,
    CollectionDiagnostic,
    CollectionResult,
    collect_announcements,
)
from .announcement_dependencies import (
    AnnouncementQuery,
    AnnouncementRuleBinding,
    plan_announcement_dependencies,
)
from .announcement_rule_schema import canonical_symbol

ADAPTER_VERSION = "announcement-fetch-adapter-2026-12-10-v1"
DATE_SOURCES = frozenset({"cninfo", "sse", "sec"})


class StatusFetcher(Protocol):
    def fetch_announcements_status(
        self, stock_codes, start: date, end: date, *, observed_at: datetime
    ) -> Mapping: ...


def _json(value) -> str:
    def default(item):
        if isinstance(item, (datetime, date)):
            return item.isoformat()
        raise TypeError("non_json_adapter_value")

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
        default=default,
    )


def _audit(value) -> str | None:
    try:
        return _json(value)
    except (TypeError, ValueError):
        return None


def _date(value) -> date:
    if isinstance(value, datetime):
        raise TypeError("date_precision_required")
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("invalid_source_date")
    return date.fromisoformat(value)


def _aware(value: datetime) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError("aware_observation_required")
    return value


def _legacy_route(code: str) -> str | None:
    """Preflight the unchanged strict method's route, never override identity.

    Mirrors fetch_announcements_status at 7d6330d2. A mismatch fails closed;
    this classifier is NOT a fallback that confirms or changes S1 identities.
    """
    from ..instruments.classifier import classify_instrument
    from ..instruments.models import InstrumentType

    raw = code.replace(".", "-")
    if re.fullmatch(r"\d{6}", raw):
        fund = classify_instrument(raw) != InstrumentType.EQUITY
        return "sse" if fund and raw.startswith("5") else "cninfo"
    if re.fullmatch(r"\d{5}", raw):
        return "hkex"
    if raw.endswith("-SI"):
        return "sgx"
    if re.fullmatch(r"[A-Z][A-Z0-9-]{0,14}", raw):
        return "sec"
    return None


def _incomplete_signal(status: Mapping) -> bool:
    """Explicit adapter pagination vocabulary; no guessing from item count."""
    if status.get("coverage_status") in ("incomplete", "unavailable"):
        return True
    if status.get("status") in ("incomplete", "unavailable", "error"):
        return True
    if any(
        k in status and (type(status[k]) is not bool or status[k] is False)
        for k in ("complete", "pagination_complete")
    ):
        return True
    if any(
        status.get(k)
        for k in (
            "has_more",
            "hasMore",
            "truncated",
            "pagination_truncated",
            "limit_reached",
            "next_page",
            "next_cursor",
        )
    ):
        return True
    for key in ("pagination", "diagnostics"):
        child = status.get(key)
        if isinstance(child, Mapping) and _incomplete_signal(child):
            return True
    return False


def normalize_source_time(row: Mapping, source: str, observed_at: datetime) -> dict:
    """Normalize only source publication evidence; never use observed/reportDate.

    CNINFO/SSE/SEC midnight placeholders are conservatively date precision.
    HK naive wall-clock times use Asia/Hong_Kong. Other non-midnight naive times
    are unresolved; aware SGX/SEC times keep their offset and declared precision.
    Future checks use the supplied observation with no tolerance or grace gate.
    """
    if not isinstance(row, Mapping):
        raise TypeError("row_must_be_object")
    now = _aware(observed_at)
    zone = ZoneInfo(SOURCE_ZONES[source])
    result = deepcopy(dict(row))
    result["raw_source_time"] = {
        key: row[key]
        for key in (
            "date",
            "publication_date",
            "published_at",
            "filingDate",
            "reportDate",
            "acceptanceDateTime",
            "time_precision",
            "observed_at",
        )
        if key in row
    }
    raw_day = row.get("publication_date")
    if raw_day is None:
        raw_day = row.get("date")
    if raw_day is None and source == "sec":
        raw_day = row.get("filingDate")  # reportDate is deliberately not a fallback.
    day = _date(raw_day) if raw_day is not None else None
    published = row.get("published_at")
    if published is None and source == "sec":
        published = row.get("acceptanceDateTime")
    raw_published = published
    if isinstance(published, str):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", published):
            if source not in DATE_SOURCES:
                raise ValueError("timestamp_missing_time")
            parsed_day = _date(published)
            if day is not None and day != parsed_day:
                raise ValueError("date_placeholder_conflict")
            day, published = parsed_day, None
        else:
            published = datetime.fromisoformat(published.replace("Z", "+00:00"))
    if published is not None and not isinstance(published, datetime):
        raise TypeError("invalid_source_timestamp")
    precision = row.get("time_precision")
    if precision not in (None, "date", "minute", "second", "microsecond", "timestamp"):
        raise ValueError("invalid_time_precision")
    midnight = published is not None and (
        published.hour,
        published.minute,
        published.second,
        published.microsecond,
    ) == (0, 0, 0, 0)
    if (
        published is not None
        and source in DATE_SOURCES
        and (
            midnight
            or precision == "date"
            or (source == "cninfo" and precision is None)
        )
    ):
        # Design 6.1: CNINFO milliseconds alone do not verify time precision.
        # Retain raw evidence; only an explicit precision declaration upgrades it.
        if day is None:
            day = published.date()  # date label, no source-zone instant is fabricated.
        elif midnight and day != published.date():
            raise ValueError("date_placeholder_conflict")
        published = None
    if published is not None:
        if published.tzinfo is None or published.utcoffset() is None:
            if source != "hkex":
                raise ValueError("source_timestamp_timezone_unresolved")
            published = published.replace(tzinfo=zone)
        if published > now:
            raise ValueError("future_source_timestamp")
        if precision == "date":
            raise ValueError("source_precision_conflict")
        if day is None:
            day = published.astimezone(zone).date()
        if precision is None or precision == "timestamp":
            precision = "microsecond" if published.microsecond else "second"
            if isinstance(raw_published, str) and re.search(
                r"[T ]\d{2}:\d{2}(?:Z|[+-]\d{2}:?\d{2})?$", raw_published
            ):
                precision = "minute"
    else:
        if day is None:
            raise ValueError("publication_date_unresolved")
        precision = "date"
    if day > now.astimezone(zone).date():
        raise ValueError("future_source_date")
    result.update(
        publication_date=day.isoformat(),
        published_at=published.isoformat() if published else None,
        time_precision=precision,
        source_timezone=SOURCE_ZONES[source],
    )
    return result


@dataclass(frozen=True)
class AdapterCall:
    source: str
    codes: tuple[str, ...]
    start: date
    end: date
    observed_at: datetime


class FetchAdapter:
    """Callable bound to a planner scope. No fetch happens during construction."""

    def __init__(
        self,
        fetcher: StatusFetcher,
        queries: Sequence[AnnouncementQuery],
        observed_at: datetime,
    ):
        self.fetcher = fetcher
        self.observed_at = _aware(observed_at)
        self.queries = {query.canonical_symbol: query for query in queries}
        if len(self.queries) != len(queries):
            raise ValueError("duplicate_planned_query")
        self.calls: list[AdapterCall] = []
        self.diagnostics: list[CollectionDiagnostic] = []

    @property
    def fetcher_call_count(self) -> int:
        return len(self.calls)

    def _diagnostic(
        self, code, source, symbol="", *, detail="", row_index=None, row=None
    ):
        raw = _audit(row) if row is not None else None
        self.diagnostics.append(
            CollectionDiagnostic(
                code,
                source,
                symbol,
                detail=detail,
                row_index=row_index,
                row_hash=hashlib.sha256(raw.encode()).hexdigest() if raw else None,
            )
        )

    def _failed(self, source, code, error):
        self._diagnostic(error, source, code)
        return {
            "available": False,
            "items": [],
            "source": source,
            "error": error,
            "coverage_start": None,
            "coverage_end": None,
            "coverage_status": "unavailable",
        }

    def __call__(self, codes: list[str], start: date, end: date) -> dict:
        start, end = _date(start), _date(end)
        if start > end:
            raise ValueError("invalid_fetch_window")
        codes = sorted({canonical_symbol(code) for code in codes})
        if not codes:
            return {}
        if not set(codes) <= self.queries.keys():
            raise ValueError("unplanned_fetch_symbol")
        sources = {self.queries[code].source for code in codes}
        if len(sources) != 1:
            raise ValueError("fetch_requires_single_planned_source")
        source = next(iter(sources))
        result, allowed = {}, []
        for code in codes:
            if _legacy_route(code) != source:
                result[code] = self._failed(source, code, "fetcher_route_conflict")
            else:
                allowed.append(code)
        if not allowed:
            return result
        self.calls.append(
            AdapterCall(source, tuple(allowed), start, end, self.observed_at)
        )
        try:
            response = self.fetcher.fetch_announcements_status(
                list(allowed), start, end, observed_at=self.observed_at
            )
        except Exception as exc:  # noqa: BLE001 - isolate a strict source call
            self._diagnostic(
                "fetcher_exception", source, detail=f"{type(exc).__name__}: {exc}"
            )
            return {
                **result,
                **{
                    code: self._failed(source, code, "fetcher_exception")
                    for code in allowed
                },
            }
        if not isinstance(response, Mapping):
            return {
                **result,
                **{
                    code: self._failed(source, code, "invalid_fetcher_response")
                    for code in allowed
                },
            }
        indexed, conflicts = {}, set()
        for key, status in response.items():
            try:
                symbol = canonical_symbol(key)
            except (TypeError, ValueError):
                self._diagnostic("invalid_response_symbol", source)
                continue
            if symbol not in allowed:
                self._diagnostic("unplanned_response_symbol", source, symbol)
                continue
            if symbol in indexed:
                conflicts.add(symbol)
            indexed[symbol] = status
        for code in allowed:
            if code not in indexed or code in conflicts:
                result[code] = self._failed(
                    source, code, "conflicting_or_missing_status"
                )
            else:
                result[code] = self._normalize(indexed[code], source, code, start, end)
        return result

    def _normalize(self, raw, source, code, start, end):
        before = len(self.diagnostics)
        if not isinstance(raw, Mapping):
            return self._failed(source, code, "invalid_fetcher_status")
        status = deepcopy(dict(raw))
        status["adapter_raw_status"] = _audit(raw)
        status["adapter_version"] = ADAPTER_VERSION
        rows = raw.get("items")
        valid_schema = type(raw.get("available")) is bool and isinstance(rows, list)
        if not valid_schema:
            self._diagnostic("invalid_status_schema", source, code)
        source_ok = raw.get("source") == source
        if not source_ok:
            self._diagnostic("status_source_conflict", source, code)
        try:
            bounds_cover = (
                _date(raw.get("coverage_start")) <= start
                and _date(raw.get("coverage_end")) >= end
            )
        except (ValueError, TypeError):
            bounds_cover = False
        if not bounds_cover:
            self._diagnostic("coverage_window_unproven", source, code)
        incomplete = _incomplete_signal(raw)
        if incomplete:
            self._diagnostic("pagination_or_coverage_incomplete", source, code)
        valid, quarantine = [], []
        for index, row in enumerate(rows if isinstance(rows, list) else []):
            try:
                if not source_ok:
                    raise ValueError("status_source_conflict")
                if not isinstance(row, Mapping):
                    raise TypeError("row_must_be_object")
                for field in ("symbol", "stock_code", "canonical_symbol"):
                    if field in row and canonical_symbol(row[field]) != code:
                        raise ValueError("row_security_conflict")
                if row.get("exchange") is not None and row["exchange"] != source:
                    raise ValueError("row_source_conflict")
                declared_source = row.get("source")
                if declared_source is not None and declared_source not in (
                    source,
                    source + "_official",
                    "official_disclosures",
                ):
                    raise ValueError("row_source_conflict")
                normalized = normalize_source_time(row, source, self.observed_at)
                valid.append(normalized)
            except (TypeError, ValueError, KeyError, OverflowError) as exc:
                self._diagnostic(
                    "adapter_row_quarantined",
                    source,
                    code,
                    detail=str(exc),
                    row_index=index,
                    row=row,
                )
                quarantine.append(
                    {"row_index": index, "error": str(exc), "raw_json": _audit(row)}
                )
        error_free = raw.get("error") is None or raw.get("error") == ""
        status_ok = raw.get("status") in (
            None,
            "available",
            "ok",
            "complete",
            "complete_empty",
        )
        coverage_ok = raw.get("coverage_status") in (None, "complete", "complete_empty")
        if rows and (
            raw.get("status") == "complete_empty"
            or raw.get("coverage_status") == "complete_empty"
        ):
            coverage_ok = False
        if not status_ok or not coverage_ok:
            self._diagnostic("status_coverage_conflict", source, code)
        complete = (
            raw.get("available") is True
            and bounds_cover
            and error_free
            and not incomplete
            and valid_schema
            and source_ok
            and not quarantine
            and status_ok
            and coverage_ok
        )
        status["coverage_status"] = (
            "complete"
            if complete
            else (
                "unavailable"
                if raw.get("available") is False or not source_ok
                else "incomplete"
            )
        )
        status["items"] = valid
        status["adapter_quarantine"] = quarantine
        status["adapter_diagnostics"] = [asdict(d) for d in self.diagnostics[before:]]
        return status


def make_fetch(
    fetcher: StatusFetcher,
    *,
    queries: Sequence[AnnouncementQuery],
    observed_at: datetime,
) -> FetchAdapter:
    """Return an S2 callback bound to confirmed planner codes and sources."""
    return FetchAdapter(fetcher, queries, observed_at)


@dataclass(frozen=True)
class AdaptedCollection:
    collection: CollectionResult
    fetcher_calls: tuple[AdapterCall, ...]

    @property
    def fetcher_call_count(self) -> int:
        return len(self.fetcher_calls)

    def to_dict(self) -> dict:
        return {
            "collection": self.collection.to_dict(),
            "fetcher_call_count": self.fetcher_call_count,
            "fetcher_calls": json.loads(_json([asdict(c) for c in self.fetcher_calls])),
        }


def collect_with_fetcher(
    config: Mapping,
    rules: Sequence[AnnouncementRuleBinding],
    *,
    slot_at: datetime,
    fetcher_factory: Callable[[], StatusFetcher],
    clock: Callable[[], datetime] | None = None,
    markets: Sequence[str] | None = None,
) -> AdaptedCollection:
    """Lazy bridge: empty plan never constructs a fetcher or calls the clock.

    Pass a stable config/rule snapshot. S2 revalidates the same inputs; the bound
    adapter rejects any newly expanded code outside the initial plan. The caller
    explicitly supplies the factory, e.g. lambda: AnnouncementFetcher(config).
    No factory, including a real constructor, is supplied by this module.
    """
    rules = tuple(rules)
    plan = plan_announcement_dependencies(
        config, rules, slot_at=slot_at, markets=markets
    )
    if not plan.queries:
        return AdaptedCollection(
            collect_announcements(config, rules, slot_at=slot_at, markets=markets), ()
        )
    observed = _aware(clock() if clock else slot_at)
    adapter = make_fetch(fetcher_factory(), queries=plan.queries, observed_at=observed)
    result = collect_announcements(
        config,
        rules,
        slot_at=slot_at,
        fetch=adapter,
        clock=lambda: observed,
        markets=markets,
    )
    result = replace(
        result, diagnostics=result.diagnostics + tuple(adapter.diagnostics)
    )
    return AdaptedCollection(result, tuple(adapter.calls))
