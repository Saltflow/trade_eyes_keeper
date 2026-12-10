"""Injected S4a orchestration. No scheduler, executor, renderer or sender.

submit_callback(payload, request_id) MUST durably deduplicate request_id and
return the same run ID even after a previous call created a run then raised.
The store cannot make an arbitrary callback exactly-once. Payloads are sealed
before the callback and every retry reads the stored payload. One invocation
attempts a release at most once; failures remain frozen for a later invocation.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Callable, Mapping, Sequence

from .announcement_admission import ActionRoute, AdmissionDecision, admit_announcements
from .announcement_collection import CollectedDocument, RuleDocumentMatch
from .announcement_fetch_adapter import StatusFetcher, collect_with_fetcher
from .announcement_identity import IdentityScope
from .announcement_payload import build_report_payload, payload_hash
from .announcement_rule_schema import AnnouncementRuleSpec
from .announcement_store import AnnouncementStore, StoredAnnouncementRule


@dataclass(frozen=True)
class ServiceDiagnostic:
    code: str
    rule_key: str = ""
    release_id: str = ""
    detail: str = ""


@dataclass(frozen=True)
class RunSummary:
    active_rules: tuple[str, ...]
    fetch_call_count: int
    documents: tuple[CollectedDocument, ...]
    matches: tuple[RuleDocumentMatch, ...]
    decisions: tuple[AdmissionDecision, ...]
    release_ids: tuple[str, ...]
    submitted_release_ids: tuple[str, ...]
    submitted_batch_ids: tuple[str, ...]
    diagnostics: tuple[ServiceDiagnostic, ...]

    def to_dict(self) -> dict:
        return json.loads(
            json.dumps(
                asdict(self),
                ensure_ascii=False,
                allow_nan=False,
                default=lambda v: v.isoformat(),
            )
        )


def _aware(value: datetime) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError("aware_service_time_required")
    return value.astimezone(timezone.utc)


def create_rule(
    store: AnnouncementStore,
    *,
    owner: str,
    number: int,
    label: str,
    spec: AnnouncementRuleSpec,
    identity_scope: IdentityScope,
    action_routes: Sequence[ActionRoute],
    request_key: str,
    now: datetime,
) -> StoredAnnouncementRule:
    """S1 confirmed scope and exact action mapping are revalidated by S3b."""
    return store.create_rule(
        owner,
        spec,
        identity_scope,
        action_routes,
        request_key,
        number=number,
        label=label,
        at=_aware(now),
    )


def run_slot(
    store: AnnouncementStore,
    config: Mapping,
    slot_at: datetime,
    fetcher_factory: Callable[[], StatusFetcher],
    submit_callback: Callable[[dict, str], str],
    clock: Callable[[], datetime] | None = None,
    markets: Sequence[str] | None = None,
    *,
    collect: bool = True,
) -> RunSummary:
    """Process accepted due releases, then optionally collect new documents.

    collect=False is a summary-only boundary: no collection/admission calls or
    config/fetcher reads. Existing release recovery and retry semantics remain.
    """
    slot_at = _aware(slot_at)
    active = store.list_active_rules()
    diagnostics, decisions = [], []
    releases, submitted, submitted_batches, attempted = set(), set(), set(), set()
    documents, matches, fetch_calls = (), (), 0

    def summary():
        return RunSummary(
            tuple(r.rule_key for r in active),
            fetch_calls,
            documents,
            matches,
            tuple(decisions),
            tuple(sorted(releases)),
            tuple(sorted(submitted)),
            tuple(sorted(submitted_batches)),
            tuple(diagnostics),
        )

    if not active:
        return summary()  # no config/factory/clock reads or callbacks
    now = _aware(clock() if clock else slot_at)
    initial = {r.rule_key: r for r in active}

    def freeze(rows, immediate=False):
        key, route = rows[0]["rule_key"], rows[0]["route_key"]
        if key not in initial:
            return
        try:
            rule = store.load_rule_by_key(key)
            if rule is None or rule.state != "active":
                return
            payload = build_report_payload(rows, rule)
            result = (
                store.freeze_immediate(
                    rows[0]["batch_id"], now, payload, payload_hash(payload)
                )
                if immediate
                else store.freeze_release(
                    key, route, now, payload, payload_hash(payload)
                )
            )
            if result["status"] == "deferred":
                diagnostics.append(
                    ServiceDiagnostic(
                        "release_deferred", key, detail=result["diagnostic"]
                    )
                )
            else:
                releases.add(result["release"]["release_id"])
        except Exception as exc:  # noqa: BLE001 - boundary failure is retained in diagnostics
            diagnostics.append(
                ServiceDiagnostic(
                    "release_freeze_failed", key, detail=f"{type(exc).__name__}: {exc}"
                )
            )

    def submit_available():
        for release in store.due_releases(now):
            id, key = release["release_id"], release["rule_key"]
            if id in attempted or key not in initial:
                continue
            attempted.add(id)
            releases.add(id)
            # Lifecycle may change between the snapshot and this iteration.
            current, rule = store.get_release(id), store.load_rule_by_key(key)
            if (
                current is None
                or current["status"] != "frozen"
                or current["eligibility"] != "eligible"
                or rule is None
                or rule.state != "active"
            ):
                continue
            try:
                run_id = submit_callback(
                    json.loads(current["payload_json"]), current["request_id"]
                )
                if (
                    not isinstance(run_id, str)
                    or not run_id.strip()
                    or run_id != run_id.strip()
                ):
                    raise ValueError("submission_run_id_required")
            except Exception as exc:  # noqa: BLE001 - boundary failure is retained in diagnostics
                reason = f"{type(exc).__name__}: {exc}"
                diagnostics.append(
                    ServiceDiagnostic("release_submit_failed", key, id, reason)
                )
                try:
                    store.mark_release_failed(id, reason, at=now)
                except Exception as mark_exc:  # noqa: BLE001 - failure recording must not hide the callback outcome
                    diagnostics.append(
                        ServiceDiagnostic(
                            "release_failure_record_failed", key, id, str(mark_exc)
                        )
                    )
                continue
            try:
                store.mark_release_submitted(id, run_id, now)
                submitted.add(id)
                submitted_batches.update(json.loads(current["member_batch_ids_json"]))
                if current["immediate_batch_id"]:
                    submitted_batches.add(current["immediate_batch_id"])
            except Exception as exc:  # noqa: BLE001 - boundary failure is retained in diagnostics
                # Callback may already have created a run. Retry ONLY the same
                # persisted request ID; never manufacture another submission.
                diagnostics.append(
                    ServiceDiagnostic(
                        "release_mark_failed", key, id, f"{type(exc).__name__}: {exc}"
                    )
                )

    # Freeze the due snapshot before any provider call. Recover unsealed old
    # immediate batches too (crash after admission but before envelope sealing).
    groups = defaultdict(list)
    for row in store.due_batches(now):
        if row["release_id"] is not None or row["rule_key"] not in initial:
            continue
        if row["status"] == "waiting":
            groups[(row["rule_key"], row["route_key"])].append(row)
        else:
            freeze([row], immediate=True)
    for _, rows in sorted(groups.items()):
        freeze(rows)
    submit_available()

    if not collect:
        return summary()

    # A callback may pause/edit/delete a rule. Only the same active revisions
    # captured at slot entry may participate in this collection.
    bindings = []
    for r in active:
        current = store.load_rule_by_key(r.rule_key)
        if (
            current is not None
            and current.state == "active"
            and current.admission_rule.binding.rule_ref == r.binding.rule_ref
        ):
            bindings.append(r.binding)
    if not bindings:
        return summary()
    try:
        adapted = collect_with_fetcher(
            config,
            bindings,
            slot_at=slot_at,
            fetcher_factory=fetcher_factory,
            clock=lambda: now,
            markets=markets,
        )
    except Exception as exc:  # noqa: BLE001 - boundary failure is retained in diagnostics
        diagnostics.append(
            ServiceDiagnostic(
                "collection_failed", detail=f"{type(exc).__name__}: {exc}"
            )
        )
        return summary()
    collection = adapted.collection
    fetch_calls, documents, matches = (
        adapted.fetcher_call_count,
        collection.documents,
        collection.matches,
    )
    diagnostics.extend(
        ServiceDiagnostic(
            "collection:" + d.code, detail=json.dumps(asdict(d), ensure_ascii=False)
        )
        for d in collection.diagnostics
    )
    by_ref = {r.binding.rule_ref: r for r in active}
    new_immediate_ids = set()
    for ref, selected in sorted(collection.per_rule_matches.items()):
        rule = by_ref[ref]
        try:
            result = admit_announcements(
                documents,
                selected,
                [rule],
                slot_at=now,
                state=store.load_state(rule.rule_key),
                round_key=slot_at.isoformat(timespec="microseconds"),
            )
            applied = store.apply_admission(rule.rule_key, result, at=now)
            decisions.extend(result.decisions)
            diagnostics.extend(
                ServiceDiagnostic("admission:" + d.code, rule.rule_key, detail=d.detail)
                for d in result.diagnostics
            )
            new_immediate_ids.update(
                d.batch_id
                for d in result.decisions
                if d.status == "immediate" and d.batch_id in applied["batch_ids"]
            )
        except Exception as exc:  # noqa: BLE001 - boundary failure is retained in diagnostics
            diagnostics.append(
                ServiceDiagnostic(
                    "admission_apply_failed",
                    rule.rule_key,
                    detail=f"{type(exc).__name__}: {exc}",
                )
            )
    for row in store.pending_batches(eligibility="eligible"):
        if row["batch_id"] in new_immediate_ids and row["release_id"] is None:
            freeze([row], immediate=True)
    submit_available()
    return summary()
