"""Pure, JSON-only announcement report context; no rendering or notification.

The base-payload hash excludes the release/request IDs which the store derives
from that hash and seals into the persisted payload. No mutable live data is
consulted when retrying a release.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Mapping, Sequence

from .announcement_admission import action_fingerprint

if TYPE_CHECKING:
    from .announcement_store import StoredAnnouncementRule


def payload_hash(payload: Mapping) -> str:
    return hashlib.sha256(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


def build_report_payload(
    batch: Mapping | Sequence[Mapping], rule: StoredAnnouncementRule
) -> dict:
    batches = [batch] if isinstance(batch, Mapping) else list(batch)
    if not batches or len({b["batch_id"] for b in batches}) != len(batches):
        raise ValueError("unique_nonempty_report_batches_required")
    routes, kinds = {b["route_key"] for b in batches}, {b["status"] for b in batches}
    if len(routes) != 1 or len(kinds) != 1 or not kinds <= {"immediate", "waiting"}:
        raise ValueError("report_batch_route_or_kind_conflict")
    route = next((r for r in rule.action_routes if r.route_key in routes), None)
    if route is None or any(b["rule_key"] != rule.rule_key for b in batches):
        raise ValueError("report_rule_or_route_mismatch")
    action = next(
        a
        for a in rule.spec.to_dict()["actions"]
        if action_fingerprint(a) == route.action_hash
    )
    docs, reasons = {}, set()
    for row in sorted(batches, key=lambda b: b["batch_id"]):
        members = json.loads(row["members_json"])
        if not members:
            raise ValueError("empty_report_batch")
        for member in members:
            d, evidence = member["document"], member["decision"]
            if (evidence["rule_key"], evidence["route_key"], evidence["batch_id"]) != (
                rule.rule_key,
                route.route_key,
                row["batch_id"],
            ):
                raise ValueError("report_member_identity_mismatch")
            match = evidence["match"]
            key = (evidence["document_event_id"], d["canonical_symbol"])
            item = {
                "document_id": d["document_id"],
                "document_event_id": evidence["document_event_id"],
                "title": d["title"],
                "url": d["url"],
                "source": d["source"],
                "published_at": d["published_at"],
                "date": d["publication_date"],
                "time_precision": d["time_precision"],
                "first_seen": evidence["first_seen"],
                "symbol": d["canonical_symbol"],
                "coverage": d["coverage"],
                "matched_keywords": match["matched_keywords"],
                "matched_alias_ids": match["matched_alias_ids"],
                "stage_hints": match["stage_hints"],
                "match_evidence": match["evidence"],
                "synonyms_version": match["synonyms_version"],
                "categories": [],
                "classification": "keyword_only_unclassified",
            }
            if key in docs and docs[key] != item:
                raise ValueError("report_document_evidence_conflict")
            docs[key] = item
            reasons.update(evidence["reasons"])
    documents = [docs[k] for k in sorted(docs)]
    value = {
        "schema_version": "announcement-report-context-v1",
        "rule_key": rule.rule_key,
        "rule_ref": rule.admission_rule.binding.rule_ref,
        "rule_label": rule.label,
        "owner": rule.owner,
        "number": rule.number,
        "route_key": route.route_key,
        "action": action,
        "batch_ids": sorted(b["batch_id"] for b in batches),
        "batch_id": batches[0]["batch_id"] if len(batches) == 1 else None,
        "kind": "summary" if kinds == {"waiting"} else "immediate",
        "delay_reasons": sorted(reasons),
        "documents": documents,
        "matched_symbols": sorted({d["symbol"] for d in documents}),
        "matched_keywords": sorted(
            {w for d in documents for w in d["matched_keywords"]}
        ),
        "matched_alias_ids": sorted(
            {w for d in documents for w in d["matched_alias_ids"]}
        ),
        "stage_hints": [
            {"document_event_id": d["document_event_id"], "symbol": d["symbol"], **hint}
            for d in documents
            for hint in d["stage_hints"]
        ],
    }
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
