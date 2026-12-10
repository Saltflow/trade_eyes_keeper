"""S3b explicit-file SQLite persistence; no runtime, executor or delivery calls.

Each S3a invocation persisted here must use ONE rule and its load_state() snapshot.
BEGIN IMMEDIATE serializes definition/lifecycle checks with snapshot CAS and batch
insertion. Admission hashes use S3a's exact internal key contract, not a second
hash algorithm. Lifecycle/submission columns overlay immutable S3a batch evidence;
they do not rewrite that evidence in state_json. due_batches is a read, NOT a claim
or permission to send: due aggregation, recovery quotas and execution remain out
of scope in S3b. S4a releases freeze payloads and reserve summary-day quotas;
callbacks still execute outside transactions and must honor request_id idempotency.
Cancellation is terminal, including across subsequent pause/resume.

The display label is stored separately: changing it never rewrites the confirmed
spec (whose hash includes its original label). creation_json retains the original
request for idempotent create retries even after edits, without another table.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Sequence

from .announcement_admission import (
    SHANGHAI,
    ActionRoute,
    AdmissionResult,
    AdmissionRule,
    action_fingerprint,
    apply_state_updates,
    empty_state,
    quota_key,
)
from .announcement_admission import (
    _key as admission_key,
)
from .announcement_dependencies import AnnouncementRuleBinding
from .announcement_identity import IdentityScope, load_identity_scope, validate_scope
from .announcement_keywords import load_catalog
from .announcement_payload import build_report_payload
from .announcement_payload import payload_hash as report_payload_hash
from .announcement_rule_schema import AnnouncementRuleSpec, normalize_announcement_rule

TABLES = (
    "announcement_rules",
    "announcement_states",
    "announcement_batches",
    "announcement_admissions",
    "announcement_releases",
)
ELIGIBILITIES = frozenset({"eligible", "paused_review", "cancelled"})
# Same lock-wait policy as TriggerStore; no provider HTTP takes place in a lock.
SQLITE_BUSY_SECONDS = 15


class AnnouncementConflict(ValueError):
    """Stale snapshot/revision or conflicting immutable identity; reload first."""


def _encode(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"nonempty_{field}_required")
    return value


def _number(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise ValueError("positive_sqlite_rule_number_required")
    return value


def _stamp(at: datetime | None = None) -> str:
    value = datetime.now(timezone.utc) if at is None else at
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError("aware_timestamp_required")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _saved_time(value: str) -> str:
    return _stamp(datetime.fromisoformat(value))


def stable_rule_key(owner: str, number: int) -> str:
    """Unambiguous owner/number tuple; label and revision never participate."""
    return admission_key("announcement-rule", _text(owner, "owner"), _number(number))


def _spec(value: AnnouncementRuleSpec | Mapping) -> AnnouncementRuleSpec:
    raw = value.to_dict() if isinstance(value, AnnouncementRuleSpec) else dict(value)
    version = raw.get("event", {}).get("synonyms_version")
    catalog = load_catalog(version) if version and version != "literal-only" else None
    normalized = normalize_announcement_rule(raw, catalog=catalog)
    if isinstance(value, AnnouncementRuleSpec) and value != normalized:
        raise ValueError("invalid_frozen_rule_spec")
    return normalized


def _definition(
    spec: AnnouncementRuleSpec | Mapping,
    identity_scope: IdentityScope | Mapping,
    routes: Sequence[ActionRoute],
) -> tuple[AnnouncementRuleSpec, IdentityScope, tuple[ActionRoute, ...]]:
    spec = _spec(spec)
    scope = (
        identity_scope
        if isinstance(identity_scope, IdentityScope)
        else load_identity_scope(identity_scope)
    )
    validate_scope(scope)
    if scope.identity_status != "confirmed" or scope.rule_hash != spec.sha256:
        raise ValueError("confirmed_identity_for_current_spec_required")
    routes = tuple(routes)
    if not routes or any(not isinstance(r, ActionRoute) for r in routes):
        raise ValueError("authenticated_action_routes_required")
    for route in routes:
        _text(route.route_key, "route_key")
    expected = {action_fingerprint(a) for a in spec.to_dict()["actions"]}
    if (
        len({r.route_key for r in routes}) != len(routes)
        or len({r.action_hash for r in routes}) != len(routes)
        or {r.action_hash for r in routes} != expected
    ):
        raise ValueError("action_route_mapping_conflict")
    return spec, scope, tuple(sorted(routes, key=lambda r: r.route_key))


@dataclass(frozen=True)
class StoredAnnouncementRule:
    owner: str
    number: int
    rule_key: str
    label: str
    spec: AnnouncementRuleSpec
    identity_scope: IdentityScope
    action_routes: tuple[ActionRoute, ...]
    state: str
    revision: int
    request_key: str
    created_at: str
    updated_at: str

    @property
    def admission_rule(self) -> AdmissionRule:
        return AdmissionRule(
            AnnouncementRuleBinding(
                f"{self.rule_key}:revision:{self.revision}",
                self.spec,
                self.identity_scope,
                self.state,
            ),
            self.rule_key,
            self.action_routes,
        )


def _rule(row: sqlite3.Row) -> StoredAnnouncementRule:
    spec, scope, routes = _definition(
        json.loads(row["spec_json"]),
        json.loads(row["identity_scope_json"]),
        [ActionRoute(**r) for r in json.loads(row["action_routes_json"])],
    )
    if row["rule_key"] != stable_rule_key(row["owner"], row["number"]):
        raise ValueError("stored_rule_key_mismatch")
    return StoredAnnouncementRule(
        row["owner"],
        row["number"],
        row["rule_key"],
        row["label"],
        spec,
        scope,
        routes,
        row["state"],
        row["revision"],
        row["request_key"],
        row["created_at"],
        row["updated_at"],
    )


class AnnouncementStore:
    def __init__(self, path: str | Path):
        if not isinstance(path, (str, Path)) or not str(path).strip():
            raise ValueError("explicit_sqlite_file_path_required")
        if str(path) == ":memory:" or str(path).lower().startswith("file:"):
            raise ValueError("explicit_sqlite_file_path_required")
        self.path = Path(path).resolve()
        if self.path.is_dir():
            raise ValueError("sqlite_path_is_directory")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection(write=True) as db:
            for sql in (
                """CREATE TABLE IF NOT EXISTS announcement_rules (
                    rule_key TEXT PRIMARY KEY, owner TEXT NOT NULL, number INTEGER NOT NULL CHECK(number>0),
                    label TEXT NOT NULL, spec_json TEXT NOT NULL, identity_scope_json TEXT NOT NULL,
                    action_routes_json TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('active','paused','deleted','ended')),
                    revision INTEGER NOT NULL CHECK(revision>0), request_key TEXT NOT NULL,
                    creation_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE(owner,number), UNIQUE(owner,request_key))""",
                """CREATE TABLE IF NOT EXISTS announcement_states (
                    rule_key TEXT PRIMARY KEY REFERENCES announcement_rules(rule_key),
                    state_json TEXT NOT NULL, base_hash TEXT NOT NULL, updated_at TEXT NOT NULL)""",
                """CREATE TABLE IF NOT EXISTS announcement_batches (
                    batch_id TEXT PRIMARY KEY, rule_key TEXT NOT NULL REFERENCES announcement_rules(rule_key),
                    route_key TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('immediate','waiting')),
                    eligibility TEXT NOT NULL CHECK(eligibility IN ('eligible','paused_review','cancelled')),
                    due_at TEXT NOT NULL, round_key TEXT NOT NULL, members_json TEXT NOT NULL,
                    created_at TEXT NOT NULL, submitted_run_id TEXT, submitted_at TEXT,
                    CHECK((submitted_run_id IS NULL) = (submitted_at IS NULL)))""",
                """CREATE TABLE IF NOT EXISTS announcement_admissions (
                    decision_key TEXT PRIMARY KEY, rule_key TEXT NOT NULL REFERENCES announcement_rules(rule_key),
                    document_event_id TEXT, route_key TEXT, status TEXT NOT NULL,
                    batch_id TEXT REFERENCES announcement_batches(batch_id), decision_json TEXT NOT NULL)""",
                """CREATE TABLE IF NOT EXISTS announcement_releases (
                    release_id TEXT PRIMARY KEY, rule_key TEXT NOT NULL REFERENCES announcement_rules(rule_key),
                    route_key TEXT NOT NULL, release_day TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
                    payload_json TEXT NOT NULL, payload_hash TEXT NOT NULL, member_batch_ids_json TEXT NOT NULL,
                    immediate_batch_id TEXT UNIQUE REFERENCES announcement_batches(batch_id),
                    status TEXT NOT NULL CHECK(status IN ('frozen','submitted','failed','unknown')),
                    eligibility TEXT NOT NULL CHECK(eligibility IN ('eligible','paused_review','cancelled')),
                    run_id TEXT, reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE(rule_key,route_key,release_day))""",
                "CREATE INDEX IF NOT EXISTS announcement_batch_due ON announcement_batches(eligibility,due_at) WHERE submitted_run_id IS NULL",
                "CREATE INDEX IF NOT EXISTS announcement_batch_rule ON announcement_batches(rule_key,submitted_run_id,eligibility)",
            ):
                db.execute(sql)
            # Additive migration confined to the announcement-owned table.
            if "release_id" not in {
                r[1] for r in db.execute("PRAGMA table_info(announcement_batches)")
            }:
                db.execute(
                    "ALTER TABLE announcement_batches ADD COLUMN release_id TEXT REFERENCES announcement_releases(release_id)"
                )

    @contextmanager
    def _connection(self, *, write: bool = False):
        db = sqlite3.connect(
            self.path, timeout=SQLITE_BUSY_SECONDS, isolation_level=None
        )
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            # Reads also have a consistent snapshot across tables/definitions.
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _find(self, db, owner: str, number: int) -> StoredAnnouncementRule:
        row = db.execute(
            "SELECT * FROM announcement_rules WHERE owner=? AND number=?",
            (_text(owner, "owner"), _number(number)),
        ).fetchone()
        if row is None:
            raise KeyError((owner, number))
        return _rule(row)

    def transaction(self):
        """Own one write transaction for additive announcement management work."""
        return self._connection(write=True)

    @staticmethod
    def _revision(rule: StoredAnnouncementRule, expected: int | None) -> None:
        if expected is not None and (
            type(expected) is not int or rule.revision != expected
        ):
            raise AnnouncementConflict("rule_revision_changed")

    @staticmethod
    def _state(db, rule_key: str) -> tuple[dict, str]:
        row = db.execute(
            "SELECT state_json,base_hash FROM announcement_states WHERE rule_key=?",
            (rule_key,),
        ).fetchone()
        if row is None:
            raise KeyError(rule_key)
        state = json.loads(row["state_json"])
        if admission_key("state", state) != row["base_hash"]:
            raise AnnouncementConflict("stored_admission_state_hash_mismatch")
        return state, row["base_hash"]

    def create_rule(
        self,
        owner: str,
        spec: AnnouncementRuleSpec | Mapping,
        identity_scope: IdentityScope | Mapping,
        action_routes: Sequence[ActionRoute],
        request_key: str,
        *,
        number: int | None = None,
        label: str | None = None,
        at: datetime | None = None,
        db: sqlite3.Connection | None = None,
    ) -> StoredAnnouncementRule:
        """Create atomically; an injected transaction remains caller-owned.

        S5b1 uses this to consume a preview and allocate its number in the same
        commit. Existing calls still open/commit their own transaction.
        """
        if db is not None:
            databases = {r[1]: r[2] for r in db.execute("PRAGMA database_list")}
            if not db.in_transaction or Path(databases["main"]).resolve() != self.path:
                raise ValueError("announcement_store_transaction_required")
        owner, request_key = _text(owner, "owner"), _text(request_key, "request_key")
        if number is not None:
            _number(number)
        spec, scope, routes = _definition(spec, identity_scope, action_routes)
        label = _text(spec.to_dict()["label"] if label is None else label, "label")
        stamp = _stamp(at)
        creation = _encode(
            {
                "spec": spec.to_dict(),
                "identity_scope": scope.to_dict(),
                "action_routes": [asdict(r) for r in routes],
                "label": label,
            }
        )
        with (self._connection(write=True) if db is None else nullcontext(db)) as connection:
            old = connection.execute(
                "SELECT * FROM announcement_rules WHERE owner=? AND request_key=?",
                (owner, request_key),
            ).fetchone()
            if old:
                if old["creation_json"] != creation or (
                    number is not None and number != old["number"]
                ):
                    raise AnnouncementConflict("request_key_payload_conflict")
                return _rule(old)
            if number is None:
                number = connection.execute(
                    "SELECT COALESCE(MAX(number),0)+1 FROM announcement_rules WHERE owner=?",
                    (owner,),
                ).fetchone()[0]
            _number(number)
            if connection.execute(
                "SELECT 1 FROM announcement_rules WHERE owner=? AND number=?",
                (owner, number),
            ).fetchone():
                raise AnnouncementConflict("owner_rule_number_conflict")
            key = stable_rule_key(owner, number)
            connection.execute(
                """INSERT INTO announcement_rules VALUES (?,?,?,?,?,?,?,'active',1,?,?,?,?)""",
                (
                    key,
                    owner,
                    number,
                    label,
                    spec.canonical_json,
                    _encode(scope.to_dict()),
                    _encode([asdict(r) for r in routes]),
                    request_key,
                    creation,
                    stamp,
                    stamp,
                ),
            )
            state = empty_state()
            connection.execute(
                "INSERT INTO announcement_states VALUES (?,?,?,?)",
                (key, _encode(state), admission_key("state", state), stamp),
            )
            return self._find(connection, owner, number)

    def load_rule(self, owner: str, number: int) -> StoredAnnouncementRule | None:
        with self._connection() as db:
            try:
                return self._find(db, owner, number)
            except KeyError:
                return None

    def list_active_rules(self) -> tuple[AdmissionRule, ...]:
        with self._connection() as db:
            return tuple(
                _rule(row).admission_rule
                for row in db.execute(
                    "SELECT * FROM announcement_rules WHERE state='active' ORDER BY owner,number"
                )
            )

    def load_state(self, rule_key: str) -> dict:
        with self._connection() as db:
            return self._state(db, rule_key)[0]

    def load_rule_by_key(self, rule_key: str) -> StoredAnnouncementRule | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM announcement_rules WHERE rule_key=?", (rule_key,)
            ).fetchone()
            return _rule(row) if row is not None else None

    def _lifecycle(
        self,
        owner: str,
        number: int,
        state: str,
        *,
        pending_policy: str | None = None,
        expected_revision: int | None = None,
        at: datetime | None = None,
    ) -> StoredAnnouncementRule:
        stamp = _stamp(at)
        if pending_policy not in {None, "send_accepted", "discard_accepted"}:
            raise ValueError("invalid_resume_pending_policy")
        with self._connection(write=True) as db:
            rule = self._find(db, owner, number)
            self._revision(rule, expected_revision)
            if rule.state == state:
                return rule
            if rule.state == "deleted" or (
                rule.state == "ended" and state != "deleted"
            ):
                raise AnnouncementConflict("terminal_rule_state")
            if state == "active":
                backlog = db.execute(
                    "SELECT 1 FROM announcement_batches WHERE rule_key=? AND submitted_run_id IS NULL AND eligibility='paused_review' LIMIT 1",
                    (rule.rule_key,),
                ).fetchone()
                if backlog and pending_policy is None:
                    raise AnnouncementConflict("resume_pending_policy_required")
                eligibility = (
                    "cancelled" if pending_policy == "discard_accepted" else "eligible"
                )
                db.execute(
                    "UPDATE announcement_batches SET eligibility=? WHERE rule_key=? AND submitted_run_id IS NULL AND eligibility='paused_review'",
                    (eligibility, rule.rule_key),
                )
                db.execute(
                    "UPDATE announcement_releases SET eligibility=?,updated_at=? WHERE rule_key=? AND status<>'submitted' AND eligibility='paused_review'",
                    (eligibility, stamp, rule.rule_key),
                )
            else:
                eligibility = "paused_review" if state == "paused" else "cancelled"
                db.execute(
                    "UPDATE announcement_batches SET eligibility=? WHERE rule_key=? AND submitted_run_id IS NULL AND eligibility<>'cancelled'",
                    (eligibility, rule.rule_key),
                )
                db.execute(
                    "UPDATE announcement_releases SET eligibility=?,updated_at=? WHERE rule_key=? AND status<>'submitted' AND eligibility<>'cancelled'",
                    (eligibility, stamp, rule.rule_key),
                )
            db.execute(
                "UPDATE announcement_rules SET state=?,revision=revision+1,updated_at=? WHERE rule_key=?",
                (state, stamp, rule.rule_key),
            )
            return self._find(db, owner, number)

    def pause(self, owner: str, number: int, **kwargs) -> StoredAnnouncementRule:
        return self._lifecycle(owner, number, "paused", **kwargs)

    def resume(self, owner: str, number: int, **kwargs) -> StoredAnnouncementRule:
        return self._lifecycle(owner, number, "active", **kwargs)

    def delete(self, owner: str, number: int, **kwargs) -> StoredAnnouncementRule:
        return self._lifecycle(owner, number, "deleted", **kwargs)

    def end(self, owner: str, number: int, **kwargs) -> StoredAnnouncementRule:
        return self._lifecycle(owner, number, "ended", **kwargs)

    def update(
        self,
        owner: str,
        number: int,
        *,
        expected_revision: int,
        label: str | None = None,
        spec: AnnouncementRuleSpec | Mapping | None = None,
        identity_scope: IdentityScope | Mapping | None = None,
        action_routes: Sequence[ActionRoute] | None = None,
        at: datetime | None = None,
    ) -> StoredAnnouncementRule:
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("positive_expected_revision_required")
        stamp = _stamp(at)
        with self._connection(write=True) as db:
            rule = self._find(db, owner, number)
            self._revision(rule, expected_revision)
            if rule.state in {"deleted", "ended"}:
                raise AnnouncementConflict("terminal_rule_state")
            new_spec, scope, routes = _definition(
                rule.spec if spec is None else spec,
                rule.identity_scope if identity_scope is None else identity_scope,
                rule.action_routes if action_routes is None else action_routes,
            )
            label = rule.label if label is None else _text(label, "label")
            semantic = (new_spec, scope, routes) != (
                rule.spec,
                rule.identity_scope,
                rule.action_routes,
            )
            if (
                semantic
                and db.execute(
                    "SELECT 1 FROM announcement_batches WHERE rule_key=? AND submitted_run_id IS NULL AND eligibility<>'cancelled' LIMIT 1",
                    (rule.rule_key,),
                ).fetchone()
            ):
                raise AnnouncementConflict("semantic_update_blocked_by_pending_batches")
            state, _ = self._state(db, rule.rule_key)
            for route in routes:
                previous = state["routes"].get(
                    admission_key("route", rule.rule_key, route.route_key)
                )
                if (
                    previous is not None
                    and previous["action_hash"] != route.action_hash
                ):
                    raise AnnouncementConflict("persisted_action_route_conflict")
            if not semantic and label == rule.label:
                return rule
            db.execute(
                """UPDATE announcement_rules SET label=?,spec_json=?,identity_scope_json=?,
                       action_routes_json=?,revision=revision+1,updated_at=? WHERE rule_key=?""",
                (
                    label,
                    new_spec.canonical_json,
                    _encode(scope.to_dict()),
                    _encode([asdict(r) for r in routes]),
                    stamp,
                    rule.rule_key,
                ),
            )
            return self._find(db, owner, number)

    def apply_admission(
        self, rule_key: str, result: AdmissionResult, *, at: datetime | None = None
    ) -> dict:
        """CAS one rule's complete S3a update; stale retries conflict, never split.

        A duplicate original proposal normally has a stale base hash. Re-evaluate
        against load_state(): S3a then returns duplicate decisions, no new batch.
        """
        if not isinstance(result, AdmissionResult):
            raise TypeError("admission_result_required")
        stamp = _stamp(at)
        with self._connection(write=True) as db:
            row = db.execute(
                "SELECT * FROM announcement_rules WHERE rule_key=?", (rule_key,)
            ).fetchone()
            if row is None:
                raise KeyError(rule_key)
            rule = _rule(row)
            if rule.state != "active":
                raise AnnouncementConflict("rule_not_active")
            ref = rule.admission_rule.binding.rule_ref
            if any(
                d.rule_key != rule_key or d.rule_ref != ref for d in result.decisions
            ):
                raise AnnouncementConflict("admission_rule_or_revision_mismatch")
            if any(d.rule_ref and d.rule_ref != ref for d in result.diagnostics):
                raise AnnouncementConflict("admission_rule_or_revision_mismatch")
            state, base_hash = self._state(db, rule_key)
            if result.state_updates.base_hash != base_hash:
                raise AnnouncementConflict("stale_admission_state_snapshot")
            changes = result.state_updates.to_dict()
            if any(changes.values()) and not result.decisions:
                raise ValueError("admission_changes_require_decisions")
            next_state = apply_state_updates(state, result.state_updates)
            routes = {r.route_key for r in rule.action_routes}
            for table, records in changes.items():
                for key, value in records.items():
                    if "rule_key" in value and value["rule_key"] != rule_key:
                        raise ValueError("cross_rule_state_update")
                    if "route_key" in value and value["route_key"] not in routes:
                        raise ValueError("unknown_admission_route")
                    if (
                        table
                        in {"batches", "occurrences", "quotas", "rounds", "routes"}
                        and key in state[table]
                        and state[table][key] != value
                    ):
                        raise AnnouncementConflict("immutable_admission_record_changed")
                    if (
                        table == "observations"
                        and key in state[table]
                        and value["first_seen"] != state[table][key]["first_seen"]
                    ):
                        raise AnnouncementConflict("first_seen_cannot_change")
            new_hash = admission_key("state", next_state)
            changed = db.execute(
                "UPDATE announcement_states SET state_json=?,base_hash=?,updated_at=? WHERE rule_key=? AND base_hash=?",
                (_encode(next_state), new_hash, stamp, rule_key, base_hash),
            )
            if changed.rowcount != 1:
                raise AnnouncementConflict("stale_admission_state_snapshot")
            for batch_id, batch in changes["batches"].items():
                if (
                    batch["rule_key"] != rule_key
                    or batch["route_key"] not in routes
                    or not batch["members"]
                ):
                    raise ValueError("invalid_admission_batch")
                for member in batch["members"]:
                    decision = member["decision"]
                    if (
                        decision["rule_key"],
                        decision["route_key"],
                        decision["batch_id"],
                        decision["status"],
                        decision["due_at"],
                    ) != (
                        rule_key,
                        batch["route_key"],
                        batch_id,
                        batch["status"],
                        batch["due_at"],
                    ):
                        raise ValueError("batch_member_contract_mismatch")
                values = (
                    batch_id,
                    rule_key,
                    batch["route_key"],
                    batch["status"],
                    _saved_time(batch["due_at"]),
                    batch["round_key"],
                    _encode(batch["members"]),
                )
                existing = db.execute(
                    "SELECT batch_id,rule_key,route_key,status,due_at,round_key,members_json FROM announcement_batches WHERE batch_id=?",
                    (batch_id,),
                ).fetchone()
                if existing:
                    if tuple(existing) != values:
                        raise AnnouncementConflict("immutable_batch_collision")
                else:
                    db.execute(
                        """INSERT INTO announcement_batches
                        (batch_id,rule_key,route_key,status,due_at,round_key,members_json,eligibility,created_at)
                        VALUES (?,?,?,?,?,?,?,'eligible',?)""",
                        (*values, stamp),
                    )
            for decision in result.decisions:
                raw = _encode(asdict(decision))
                if decision.route_key is not None and decision.route_key not in routes:
                    raise ValueError("unknown_admission_route")
                if decision.batch_id is not None:
                    linked = db.execute(
                        "SELECT rule_key,route_key FROM announcement_batches WHERE batch_id=?",
                        (decision.batch_id,),
                    ).fetchone()
                    if linked is None or tuple(linked) != (
                        rule_key,
                        decision.route_key,
                    ):
                        raise ValueError("decision_batch_link_mismatch")
                db.execute(
                    "INSERT OR IGNORE INTO announcement_admissions VALUES (?,?,?,?,?,?,?)",
                    (
                        admission_key("decision", rule_key, raw),
                        rule_key,
                        decision.document_event_id,
                        decision.route_key,
                        decision.status,
                        decision.batch_id,
                        raw,
                    ),
                )
            return {
                "status": "applied",
                "base_hash": new_hash,
                "batch_ids": tuple(sorted(changes["batches"])),
            }

    def pending_batches(
        self, *, eligibility: str | None = None, rule_key: str | None = None
    ) -> tuple[dict, ...]:
        if eligibility is not None and eligibility not in ELIGIBILITIES:
            raise ValueError("invalid_batch_eligibility")
        clauses, args = ["submitted_run_id IS NULL"], []
        if eligibility is not None:
            clauses.append("eligibility=?")
            args.append(eligibility)
        if rule_key is not None:
            clauses.append("rule_key=?")
            args.append(rule_key)
        with self._connection() as db:
            return tuple(
                dict(r)
                for r in db.execute(
                    "SELECT * FROM announcement_batches WHERE "
                    + " AND ".join(clauses)
                    + " ORDER BY due_at,batch_id",
                    args,
                )
            )

    def due_batches(self, at: datetime) -> tuple[dict, ...]:
        if at is None:
            raise ValueError("explicit_due_query_time_required")
        stamp = _stamp(at)
        with self._connection() as db:
            return tuple(
                dict(r)
                for r in db.execute(
                    """SELECT b.* FROM announcement_batches b
                JOIN announcement_rules r ON r.rule_key=b.rule_key
                WHERE b.submitted_run_id IS NULL AND b.eligibility='eligible' AND b.due_at<=?
                  AND r.state='active' ORDER BY b.due_at,b.batch_id""",
                    (stamp,),
                )
            )

    def mark_batch_submitted(self, batch_id: str, run_id: str, at: datetime) -> dict:
        if at is None:
            raise ValueError("explicit_submission_time_required")
        run_id, stamp = _text(run_id, "run_id"), _stamp(at)
        with self._connection(write=True) as db:
            row = db.execute(
                "SELECT b.*,r.state AS rule_state FROM announcement_batches b JOIN announcement_rules r ON r.rule_key=b.rule_key WHERE b.batch_id=?",
                (batch_id,),
            ).fetchone()
            if row is None:
                raise KeyError(batch_id)
            if row["submitted_run_id"] is not None:
                if row["submitted_run_id"] != run_id:
                    raise AnnouncementConflict("batch_already_submitted_to_other_run")
            else:
                if row["release_id"] is not None:
                    raise AnnouncementConflict("batch_submission_requires_release")
                if row["rule_state"] != "active" or row["eligibility"] != "eligible":
                    raise AnnouncementConflict("batch_not_eligible")
                if row["due_at"] > stamp:
                    raise AnnouncementConflict("batch_not_due")
                db.execute(
                    "UPDATE announcement_batches SET submitted_run_id=?,submitted_at=? WHERE batch_id=? AND submitted_run_id IS NULL",
                    (run_id, stamp, batch_id),
                )
            return dict(
                db.execute(
                    "SELECT * FROM announcement_batches WHERE batch_id=?", (batch_id,)
                ).fetchone()
            )

    def freeze_release(
        self,
        rule_key: str,
        route_key: str,
        now: datetime,
        payload: Mapping,
        payload_hash: str,
    ) -> dict:
        """Atomically freeze ALL due, unlinked waiting batches or return defer.

        The caller's payload includes an exact batch_ids snapshot. A changed
        member set or rule revision conflicts rather than omitting new evidence.
        Defer leaves original due times untouched; next invocation can aggregate
        the whole outstanding set. Retry existing releases through due_releases.
        """
        return self._freeze(rule_key, route_key, now, payload, payload_hash)

    def freeze_immediate(
        self, batch_id: str, now: datetime, payload: Mapping, payload_hash: str
    ) -> dict:
        """Seal a S3a-reserved batch, including recovery after admission commit.

        immediate_batch_id is separate: member_batch_ids_json contains ONLY
        waiting batches. No second daily quota is taken for this immediate.
        """
        return self._freeze(
            payload["rule_key"],
            payload["route_key"],
            now,
            payload,
            payload_hash,
            immediate_batch_id=batch_id,
        )

    def _freeze(
        self, rule_key, route_key, now, payload, payload_hash, immediate_batch_id=None
    ) -> dict:
        if now is None:
            raise ValueError("explicit_release_time_required")
        stamp = _stamp(now)
        encoded = _encode(payload)
        payload = json.loads(encoded)
        if report_payload_hash(payload) != payload_hash:
            raise ValueError("release_payload_hash_mismatch")
        ids = payload.get("batch_ids")
        if (
            not isinstance(ids, list)
            or not ids
            or any(not isinstance(i, str) for i in ids)
            or ids != sorted(set(ids))
        ):
            raise ValueError("release_member_ids_required")
        with self._connection(write=True) as db:
            row = db.execute(
                "SELECT * FROM announcement_rules WHERE rule_key=?", (rule_key,)
            ).fetchone()
            if row is None:
                raise KeyError(rule_key)
            rule = _rule(row)
            if rule.state != "active":
                raise AnnouncementConflict("rule_not_active")
            # Existing sealed payload wins even if the display label later changes.
            supplied = [
                db.execute(
                    "SELECT * FROM announcement_batches WHERE batch_id=? AND rule_key=? AND route_key=?",
                    (id, rule_key, route_key),
                ).fetchone()
                for id in ids
            ]
            if any(b is None for b in supplied):
                raise AnnouncementConflict("release_members_changed")
            links = {b["release_id"] for b in supplied}
            if len(links) == 1 and None not in links:
                old = db.execute(
                    "SELECT * FROM announcement_releases WHERE release_id=?",
                    (next(iter(links)),),
                ).fetchone()
                old_ids = (
                    json.loads(old["member_batch_ids_json"])
                    if old["immediate_batch_id"] is None
                    else [old["immediate_batch_id"]]
                )
                if old_ids != ids or old["payload_hash"] != payload_hash:
                    raise AnnouncementConflict("frozen_release_payload_conflict")
                return {"status": "existing", "release": dict(old)}
            if links != {None}:
                raise AnnouncementConflict("release_members_changed")
            if immediate_batch_id is None:
                batches = db.execute(
                    """SELECT * FROM announcement_batches WHERE rule_key=? AND route_key=?
                    AND status='waiting' AND eligibility='eligible' AND due_at<=?
                    AND submitted_run_id IS NULL AND release_id IS NULL ORDER BY batch_id""",
                    (rule_key, route_key, stamp),
                ).fetchall()
                day = now.astimezone(SHANGHAI).date()
            else:
                batches = supplied
                if ids != [immediate_batch_id] or batches[0]["status"] != "immediate":
                    raise ValueError("single_immediate_batch_required")
                if (
                    batches[0]["eligibility"] != "eligible"
                    or batches[0]["submitted_run_id"] is not None
                    or batches[0]["due_at"] > stamp
                ):
                    raise AnnouncementConflict("batch_not_eligible_or_due")
                day = (
                    datetime.fromisoformat(batches[0]["due_at"])
                    .astimezone(SHANGHAI)
                    .date()
                )
            if [b["batch_id"] for b in batches] != ids:
                raise AnnouncementConflict("release_members_changed")
            if build_report_payload([dict(b) for b in batches], rule) != payload:
                raise AnnouncementConflict("release_payload_or_rule_changed")
            state, old_hash = self._state(db, rule_key)
            quota = quota_key(rule_key, route_key, day)
            occupied = state["quotas"].get(quota)
            if immediate_batch_id is None and occupied is not None:
                return {
                    "status": "deferred",
                    "diagnostic": "daily_quota_occupied",
                    "rule_key": rule_key,
                    "route_key": route_key,
                }
            if immediate_batch_id is not None and (
                occupied is None or occupied.get("batch_id") != immediate_batch_id
            ):
                raise AnnouncementConflict("immediate_quota_not_reserved")
            release_id = admission_key(
                "release", rule_key, route_key, day.isoformat(), ids, payload_hash
            )
            request_id = "announcement-report:" + release_id
            sealed = {**payload, "release_id": release_id, "request_id": request_id}
            db.execute(
                """INSERT INTO announcement_releases
                (release_id,rule_key,route_key,release_day,request_id,payload_json,payload_hash,
                 member_batch_ids_json,immediate_batch_id,status,eligibility,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,'frozen','eligible',?,?)""",
                (
                    release_id,
                    rule_key,
                    route_key,
                    day.isoformat(),
                    request_id,
                    _encode(sealed),
                    payload_hash,
                    _encode(ids if immediate_batch_id is None else []),
                    immediate_batch_id,
                    stamp,
                    stamp,
                ),
            )
            if immediate_batch_id is None:
                state["quotas"][quota] = {
                    "release_id": release_id,
                    "rule_key": rule_key,
                    "route_key": route_key,
                    "day": day.isoformat(),
                    "reason": "summary_release",
                }
                changed = db.execute(
                    "UPDATE announcement_states SET state_json=?,base_hash=?,updated_at=? WHERE rule_key=? AND base_hash=?",
                    (
                        _encode(state),
                        admission_key("state", state),
                        stamp,
                        rule_key,
                        old_hash,
                    ),
                )
                if changed.rowcount != 1:
                    raise AnnouncementConflict("stale_admission_state_snapshot")
            for id in ids:
                db.execute(
                    "UPDATE announcement_batches SET release_id=? WHERE batch_id=? AND release_id IS NULL",
                    (release_id, id),
                )
            return {
                "status": "frozen",
                "release": dict(
                    db.execute(
                        "SELECT * FROM announcement_releases WHERE release_id=?",
                        (release_id,),
                    ).fetchone()
                ),
            }

    def get_release(self, release_id: str) -> dict | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM announcement_releases WHERE release_id=?", (release_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def due_releases(self, now: datetime) -> tuple[dict, ...]:
        if now is None:
            raise ValueError("explicit_release_time_required")
        stamp = _stamp(now)
        with self._connection() as db:
            return tuple(
                dict(r)
                for r in db.execute(
                    """SELECT x.* FROM announcement_releases x
                JOIN announcement_rules r ON r.rule_key=x.rule_key
                WHERE x.status='frozen' AND x.eligibility='eligible' AND r.state='active'
                  AND x.created_at<=? ORDER BY x.created_at,x.release_id""",
                    (stamp,),
                )
            )

    def mark_release_failed(
        self, release_id: str, reason: str, *, at: datetime | None = None
    ) -> None:
        """Keep status=frozen for retry; do not change payload, members or quota."""
        reason, stamp = _text(reason, "release_failure_reason"), _stamp(at)
        with self._connection(write=True) as db:
            if (
                db.execute(
                    "SELECT 1 FROM announcement_releases WHERE release_id=?",
                    (release_id,),
                ).fetchone()
                is None
            ):
                raise KeyError(release_id)
            db.execute(
                "UPDATE announcement_releases SET reason=?,updated_at=? WHERE release_id=? AND status='frozen'",
                (reason, stamp, release_id),
            )

    def mark_release_submitted(
        self, release_id: str, run_id: str, at: datetime
    ) -> dict:
        if at is None:
            raise ValueError("explicit_submission_time_required")
        run_id, stamp = _text(run_id, "run_id"), _stamp(at)
        with self._connection(write=True) as db:
            row = db.execute(
                "SELECT * FROM announcement_releases WHERE release_id=?", (release_id,)
            ).fetchone()
            if row is None:
                raise KeyError(release_id)
            if row["status"] == "submitted":
                if row["run_id"] != run_id:
                    raise AnnouncementConflict("release_already_submitted_to_other_run")
                return dict(row)
            if row["status"] != "frozen":
                raise AnnouncementConflict("release_not_frozen")
            # Record an actual callback receipt even if pause/delete raced with
            # the callback: cancelling local eligibility cannot undo that run.
            for b in db.execute(
                "SELECT * FROM announcement_batches WHERE release_id=?", (release_id,)
            ):
                if (
                    b["submitted_run_id"] is not None
                    and b["submitted_run_id"] != run_id
                ):
                    raise AnnouncementConflict("batch_already_submitted_to_other_run")
            db.execute(
                "UPDATE announcement_releases SET status='submitted',run_id=?,reason=NULL,updated_at=? WHERE release_id=?",
                (run_id, stamp, release_id),
            )
            db.execute(
                "UPDATE announcement_batches SET submitted_run_id=?,submitted_at=? WHERE release_id=? AND submitted_run_id IS NULL",
                (run_id, stamp, release_id),
            )
            return dict(
                db.execute(
                    "SELECT * FROM announcement_releases WHERE release_id=?",
                    (release_id,),
                ).fetchone()
            )

    def snapshot(self) -> dict:
        """Consistent raw SQL projections, including cancelled/submitted history."""
        with self._connection() as db:
            return {
                table: [
                    dict(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY 1")
                ]
                for table in TABLES
            }
