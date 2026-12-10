"""Offline announcement preview/confirmation management, not a Bot transport.

owner/chat and optional route keys MUST come from the future authenticated caller,
never model-generated rule fields. Tokens bind that supplied identity; they are
not authentication. Explicit config/records are local snapshots, never fetched.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import datetime, timedelta, timezone

from zoneinfo import ZoneInfo

from .announcement_admission import ActionRoute, action_fingerprint
from .announcement_dependencies import WEEKDAY_SLOTS, WEEKEND_SLOTS
from .announcement_identity import (
    confirm_rule_identities,
    load_identity_scope,
    preview_rule_identities,
)
from .announcement_keywords import NORMALIZATION_VERSION, load_catalog
from .announcement_rule_schema import normalize_announcement_rule
from .announcement_store import AnnouncementStore, StoredAnnouncementRule, _rule

# User-approved S5b1 policy: pending confirmation expires after ten minutes.
DEFAULT_PREVIEW_TTL_SECONDS = 600
# Explicit P1a published catalog, not a mutable "latest" lookup. Literal keywords
# stay literal; only explicitly selected topics automatically expand aliases.
DEFAULT_TOPIC_VERSION = "asset-topics-2026-12-10-v2"
PREVIEW_VERSION = "announcement-preview-v1"
SHANGHAI = ZoneInfo("Asia/Shanghai")


class AnnouncementPreviewError(ValueError):
    def __init__(self, code: str, diagnostics=()):
        super().__init__(code)
        self.code = code
        self.diagnostics = tuple(diagnostics)


def _json(value) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _hash(value) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise AnnouncementPreviewError(f"nonempty_{field}_required")
    return value


def _now(value: datetime) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise AnnouncementPreviewError("aware_management_time_required")
    return value.astimezone(timezone.utc)


def _tables(db):
    # Lazy additive tables: constructing/using S3b without this service keeps its
    # old table inventory and snapshot() API unchanged.
    db.execute("""CREATE TABLE IF NOT EXISTS announcement_previews (
        token_digest TEXT PRIMARY KEY, owner TEXT NOT NULL, chat TEXT NOT NULL,
        preview_json TEXT NOT NULL, preview_hash TEXT NOT NULL,
        created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
        confirmed_rule_key TEXT REFERENCES announcement_rules(rule_key),
        confirmed_at TEXT, receipt_json TEXT,
        CHECK((confirmed_rule_key IS NULL) = (receipt_json IS NULL)),
        CHECK((confirmed_rule_key IS NULL) = (confirmed_at IS NULL)))""")
    db.execute("""CREATE TABLE IF NOT EXISTS announcement_rule_numbers (
        owner TEXT PRIMARY KEY, next_number INTEGER NOT NULL CHECK(next_number>0))""")


def _next_number(db, owner):
    """Reserve under the SAME BEGIN IMMEDIATE as token consumption and create."""
    highest = db.execute(
        "SELECT COALESCE(MAX(number),0) FROM announcement_rules WHERE owner=?", (owner,)
    ).fetchone()[0]
    counter = db.execute(
        "SELECT next_number FROM announcement_rule_numbers WHERE owner=?", (owner,)
    ).fetchone()
    number = max(highest + 1, counter[0] if counter else 1)
    if number >= 2**63 - 1:  # SQLite INTEGER must also hold the next reservation.
        raise AnnouncementPreviewError("announcement_number_space_exhausted")
    db.execute(
        "INSERT INTO announcement_rule_numbers VALUES (?,?) "
        "ON CONFLICT(owner) DO UPDATE SET next_number=excluded.next_number",
        (owner, number + 1),
    )
    return number


def _record(rule: StoredAnnouncementRule) -> dict:
    return {
        "namespace": "announcements",
        "owner": rule.owner,
        "number": rule.number,
        "rule_key": rule.rule_key,
        "label": rule.label,
        "state": rule.state,
        "revision": rule.revision,
        "spec": rule.spec.to_dict(),
        "identity_scope": rule.identity_scope.to_dict(),
        "action_routes": [asdict(r) for r in rule.action_routes],
        "created_at": rule.created_at,
        "updated_at": rule.updated_at,
    }


def _capabilities(spec, scope):
    fields = spec.to_dict()["event"]["keyword_fields"]
    rows = []
    for identity in scope.identities:
        field = "primaryDocDescription" if identity.market == "US" else "title"
        gaps = []
        if field not in fields:
            gaps.append("keyword_field_unavailable:" + field)
        elif identity.market == "US":
            gaps.append("SEC_description_required_not_form_label;no_body_parsing")
        for term in spec.selection.terms:
            if term.alias_id and (
                identity.market not in term.markets
                or not set(fields) & set(term.fields)
            ):
                gaps.append("alias_not_applicable:" + term.alias_id)
        rows.append(
            {
                "symbol": identity.canonical_symbol,
                "field": field,
                "available": field in fields,
                "gaps": gaps,
            }
        )
    return rows


def preview_rule(
    store: AnnouncementStore,
    owner: str,
    chat: str,
    *,
    label: str,
    keywords: Sequence[str] = (),
    topics: Sequence[str] = (),
    symbols: Sequence[str] | None = None,
    actions: Sequence = ("daily",),
    now: datetime,
    config: Mapping | None = None,
    identity_records: Mapping | None = None,
    synonyms_version: str | None = None,
    keyword_fields: Sequence[str] = ("title",),
    route_keys: Mapping[str, str] | None = None,
    ttl_seconds: int = DEFAULT_PREVIEW_TTL_SECONDS,
) -> dict:
    """Persist an inferred preview, never a rule. Pool input must be explicit."""
    owner, chat = _text(owner, "owner"), _text(chat, "chat")
    now = _now(now)
    if type(ttl_seconds) is not int or ttl_seconds <= 0:
        raise AnnouncementPreviewError("positive_preview_ttl_required")
    if config is not None and not isinstance(config, Mapping):
        raise AnnouncementPreviewError("config_must_be_mapping")
    for values in (keywords, topics, actions, keyword_fields):
        if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
            raise AnnouncementPreviewError("selector_lists_required")
    if symbols is None and config is None:
        raise AnnouncementPreviewError("explicit_config_for_pool_required")
    if symbols is not None and (
        isinstance(symbols, (str, bytes)) or not isinstance(symbols, Sequence)
    ):
        raise AnnouncementPreviewError("symbols_must_be_list")
    version = (
        synonyms_version
        if synonyms_version is not None
        else DEFAULT_TOPIC_VERSION
        if topics
        else "literal-only"
    )
    _text(version, "synonyms_version")
    catalog = load_catalog(version) if version != "literal-only" else None
    event = {
        "kind": "announcement.classified",
        "policy_version": "announcement_v1",
        "selection": "keyword",
        "keywords": list(keywords),
        "topics": list(topics),
        "normalization_version": NORMALIZATION_VERSION,
        "synonyms_version": version,
        "keyword_fields": list(keyword_fields),
    }
    if symbols is not None:
        event["symbols"] = list(symbols)
    normalized_actions = [{"kind": a} if isinstance(a, str) else a for a in actions]
    spec = normalize_announcement_rule(
        {"label": label, "event": event, "actions": normalized_actions}, catalog=catalog
    )
    for action in spec.to_dict()["actions"]:
        if set(action["payload"]) & {
            "owner",
            "chat",
            "chat_id",
            "route",
            "route_key",
            "sender",
            "sender_id",
            "_trigger_context",
            "_announcement_context",
        }:
            raise AnnouncementPreviewError("action_cannot_supply_authority")
    scope = preview_rule_identities(
        spec,
        config if config is not None else {},
        observed_at=now,
        records=identity_records,
    )
    if (
        scope.diagnostics
        or not scope.symbols
        or len(scope.identities) != len(scope.symbols)
    ):
        raise AnnouncementPreviewError(
            "identity_unresolved", [asdict(d) for d in scope.diagnostics]
        )
    capabilities = _capabilities(spec, scope)
    if not any(row["available"] for row in capabilities):
        raise AnnouncementPreviewError("keyword_field_unavailable", capabilities)
    hashes = {action_fingerprint(a) for a in spec.to_dict()["actions"]}
    if len(hashes) != len(spec.to_dict()["actions"]):
        raise AnnouncementPreviewError("action_route_mapping_conflict")
    if route_keys is not None and (
        not isinstance(route_keys, Mapping) or set(route_keys) != hashes
    ):
        raise AnnouncementPreviewError("action_route_mapping_conflict")
    routes = [
        ActionRoute(
            h,
            _text(route_keys[h], "route_key")
            if route_keys is not None
            else "announcement-route:" + _hash([owner, chat, h]),
        )
        for h in sorted(hashes)
    ]
    if len({r.route_key for r in routes}) != len(routes):
        raise AnnouncementPreviewError("action_route_mapping_conflict")
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    expires = now + timedelta(seconds=ttl_seconds)
    view = {
        "version": PREVIEW_VERSION,
        "status": "pending_confirmation",
        "owner": owner,
        "chat": chat,
        "token_digest": digest,
        "created_at": now.isoformat(),
        "expires_at": expires.isoformat(),
        "spec": spec.to_dict(),
        "spec_hash": spec.sha256,
        "identity_scope": scope.to_dict(),
        "expanded_terms": [asdict(t) for t in spec.selection.terms],
        "action_routes": [asdict(r) for r in routes],
        "capabilities": capabilities,
        "diagnostics": list(spec.diagnostics),
        "slots": {
            "timezone": "Asia/Shanghai",
            "weekdays": sorted(WEEKDAY_SLOTS),
            "weekends_A_only": sorted(WEEKEND_SLOTS),
            "summary_every_day": "09:50",
        },
        "policy": {
            "first_batch": "same_day_immediate_when_quota_free",
            "summary": "discovery_next_natural_day_09:50",
            "same_day_quota": "one_per_rule_and_route",
            "exact_admission_hours": 24,
            "date_deadline": "source_D_plus_2_midnight_exclusive",
            "series_cooldown_seconds": spec.to_dict()["event"][
                "series_cooldown_seconds"
            ],
        },
        "coverage_gaps": [
            "19:00 后至次日首槽（含23:00–07:00）不采，不能保证当天发现全部公告",
            "周末 HK/SGX/US 不采；周末09:50只汇总，不采新公告",
            "身份是本地推断，不是交易所核验；名称缺失不补造",
            "全池确认只覆盖本次快照，新增标的需重新预览确认",
        ],
        "confirmation_required": True,
        "confirmation_message": "请核对标的身份、匹配词及别名、报告动作和覆盖缺口后确认；预览本身不创建规则。",
    }
    if any(
        t.alias_id == "asset_injection.share_purchase" for t in spec.selection.terms
    ):
        view["coverage_gaps"].append(
            "资产注入自动展开发行股份购买资产：P发行结果与B解禁均会命中；B仅标解禁后续/后续进展，不表示新资产注入发生，不默认排除解禁"
        )
    digest_view = _hash(view)
    with store.transaction() as db:
        _tables(db)
        db.execute(
            "INSERT INTO announcement_previews "
            "(token_digest,owner,chat,preview_json,preview_hash,created_at,expires_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                digest,
                owner,
                chat,
                _json(view),
                digest_view,
                view["created_at"],
                view["expires_at"],
            ),
        )
    return {**view, "preview_token": token, "preview_hash": digest_view}


def confirm_preview(
    store: AnnouncementStore,
    owner: str,
    chat: str,
    *,
    token: str,
    now: datetime,
    expected_preview_hash: str | None = None,
) -> dict:
    """Confirm exactly one unexpired preview; all writes commit or roll back together.

    The call itself is the caller's explicit acceptance receipt. Expiry applies
    to all token uses, including replays; an expired token never alters its rule.
    """
    owner, chat = _text(owner, "owner"), _text(chat, "chat")
    token = _text(token, "preview_token")
    now = _now(now)
    digest = hashlib.sha256(token.encode()).hexdigest()
    with store.transaction() as db:
        _tables(db)
        row = db.execute(
            "SELECT * FROM announcement_previews WHERE token_digest=?", (digest,)
        ).fetchone()
        if row is None or row["owner"] != owner or row["chat"] != chat:
            raise AnnouncementPreviewError("preview_token_mismatch")
        try:
            view = json.loads(row["preview_json"])
        except (ValueError, TypeError) as exc:
            raise AnnouncementPreviewError("preview_payload_invalid") from exc
        if not isinstance(view, dict):
            raise AnnouncementPreviewError("preview_payload_invalid")
        if (
            not hmac.compare_digest(_hash(view), row["preview_hash"])
            or (
                expected_preview_hash is not None
                and expected_preview_hash != row["preview_hash"]
            )
            or any(
                view.get(k) != row[k]
                for k in ("owner", "chat", "token_digest", "created_at", "expires_at")
            )
            or view.get("version") != PREVIEW_VERSION
        ):
            raise AnnouncementPreviewError("preview_hash_mismatch")
        if now < datetime.fromisoformat(row["created_at"]):
            raise AnnouncementPreviewError("confirmation_predates_preview")
        if now >= datetime.fromisoformat(row["expires_at"]):
            raise AnnouncementPreviewError("preview_expired")
        if row["confirmed_rule_key"] is not None:
            return json.loads(row["receipt_json"])
        scope = confirm_rule_identities(
            load_identity_scope(view["identity_scope"]),
            expected_preview_hash=view["identity_scope"]["sha256"],
            accepted=True,
            confirmed_by=owner,
            confirmed_at=now,
        )
        if scope.rule_hash != view["spec_hash"]:
            raise AnnouncementPreviewError("preview_rule_hash_mismatch")
        number = _next_number(db, owner)
        record = store.create_rule(
            owner,
            view["spec"],
            scope,
            [ActionRoute(**r) for r in view["action_routes"]],
            "announcement-preview:" + digest,
            number=number,
            label=view["spec"]["label"],
            at=now,
            db=db,
        )
        receipt = {
            "status": "created",
            "number": record.number,
            "rule_key": record.rule_key,
            "preview_hash": row["preview_hash"],
            "rule": _record(record),
        }
        db.execute(
            "UPDATE announcement_previews SET confirmed_rule_key=?,confirmed_at=?,receipt_json=? WHERE token_digest=?",
            (record.rule_key, now.isoformat(), _json(receipt), digest),
        )
        return receipt


def _next_collection(rule: StoredAnnouncementRule, now: datetime) -> str | None:
    if rule.state != "active":
        return None
    has_a = any(i.market == "A" for i in rule.identity_scope.identities)
    local = now.astimezone(SHANGHAI)
    # At most one natural week is needed; weekdays always have five slots.
    for offset in range(7):
        day = local + timedelta(days=offset)
        times = WEEKDAY_SLOTS if day.weekday() < 5 else WEEKEND_SLOTS if has_a else ()
        for value in sorted(times):
            hour, minute = map(int, value.split(":"))
            at = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if at > local:
                return at.isoformat()
    return None


def _next_summary(rule: StoredAnnouncementRule, now: datetime) -> str | None:
    if rule.state != "active":
        return None
    local = now.astimezone(SHANGHAI)
    at = local.replace(hour=9, minute=50, second=0, microsecond=0)
    if at <= local:
        at += timedelta(days=1)
    return at.isoformat()


def list_rules(
    store: AnnouncementStore, owner: str, *, now: datetime | None = None
) -> list[dict]:
    owner = _text(owner, "owner")
    now = _now(now if now is not None else datetime.now(timezone.utc))
    result = []
    with store._connection() as db:
        for row in db.execute(
            "SELECT * FROM announcement_rules WHERE owner=? ORDER BY number", (owner,)
        ):
            record = _rule(row)
            batch = db.execute(
                "SELECT * FROM announcement_batches WHERE rule_key=? ORDER BY created_at DESC,batch_id DESC LIMIT 1",
                (record.rule_key,),
            ).fetchone()
            pending = db.execute(
                "SELECT MIN(CASE WHEN status='waiting' THEN due_at END),COUNT(*) "
                "FROM announcement_batches WHERE rule_key=? "
                "AND submitted_run_id IS NULL AND eligibility='eligible'",
                (record.rule_key,),
            ).fetchone()
            coverages = []
            if batch:
                for member in json.loads(batch["members_json"]):
                    doc = member["document"]
                    coverages.append(
                        {
                            "symbol": doc["canonical_symbol"],
                            "source": doc["source"],
                            "status": doc["coverage"],
                            "first_seen": doc["first_seen"],
                        }
                    )
            slot = _next_collection(record, now)
            summary_slot = _next_summary(record, now)
            result.append(
                {
                    **_record(record),
                    "next_slot": min(s for s in (slot, summary_slot) if s)
                    if slot or summary_slot
                    else None,
                    "next_collection_slot": slot,
                    "next_summary_slot": summary_slot,
                    "next_digest_due": pending[0] if record.state == "active" else None,
                    "pending_count": pending[1],
                    "last_batch": {
                        k: batch[k]
                        for k in (
                            "batch_id",
                            "status",
                            "eligibility",
                            "due_at",
                            "submitted_run_id",
                        )
                    }
                    if batch
                    else None,
                    "coverages": coverages,
                    "last_complete_coverage": None,
                    "coverage_diagnostic": "latest_accepted_batch_only;collection_watermark_not_persisted",
                }
            )
    return result


def pause_rule(
    store: AnnouncementStore,
    owner: str,
    number: int,
    *,
    now: datetime,
    expected_revision=None,
) -> dict:
    return _record(
        store.pause(owner, number, at=_now(now), expected_revision=expected_revision)
    )


def resume_rule(
    store: AnnouncementStore,
    owner: str,
    number: int,
    *,
    now: datetime,
    pending_policy=None,
    expected_revision=None,
) -> dict:
    return _record(
        store.resume(
            owner,
            number,
            at=_now(now),
            pending_policy=pending_policy,
            expected_revision=expected_revision,
        )
    )


def delete_rule(
    store: AnnouncementStore,
    owner: str,
    number: int,
    *,
    now: datetime,
    expected_revision=None,
) -> dict:
    return _record(
        store.delete(owner, number, at=_now(now), expected_revision=expected_revision)
    )
