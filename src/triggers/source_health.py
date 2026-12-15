"""Reconcile declared event feeds and a known payment date with actual work."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

from .dividend_lifecycle import PATH
from .evaluator import dividend_target, event_occurrences
from .facts import Q3_KIND, FactSnapshot, FactValue, monitored_symbols
from .models import timestamp
from .store import TriggerStore

PAYMENT = "events.dividend.next_payment"
DISCLOSURES = "events." + Q3_KIND
LABELS = {PAYMENT: "派息日历", PATH: "分红状态日历", DISCLOSURES: "三季报公告"}


def source_checks(dependencies: set[str], snapshot: FactSnapshot) -> dict:
    """A successful empty read differs from absent, invalid or partial data."""
    checks = {}
    for path in sorted(set(LABELS).intersection(dependencies)):
        fact = snapshot.facts.get(path)
        status = getattr(fact, "status", None)
        value = getattr(fact, "value", None)
        if path == DISCLOSURES:
            rows = value
            missing = sum(
                1
                for k, v in snapshot.facts.items()
                if k.startswith("announcements.")
                and k.endswith(".coverage")
                and v.status != "available"
            )
        else:
            rows = value.get("events") if isinstance(value, dict) else None
            coverage = (value.get("coverage") or []) if isinstance(value, dict) else []
            missing = sum(
                1
                for c in coverage
                if isinstance(c, dict) and c.get("status") != "available"
            )
        if (
            path == DISCLOSURES
            and status == "unknown"
            and missing
            and any(
                k.startswith("announcements.")
                and k.endswith(".coverage")
                and v.status == "available"
                for k, v in snapshot.facts.items()
            )
        ):
            status = "partial"
        if status not in ("available", "partial") or not isinstance(rows, list):
            status = "unavailable"
        elif missing:
            status = "partial"
        checks[path] = {
            "status": status,
            "rows": len(rows) if isinstance(rows, list) else None,
            **(
                {"reason": "budget_exhausted"}
                if "fact collection budget exhausted" in str(getattr(fact, "error", ""))
                else {}
            ),
            "gaps": missing,
        }
    return checks


def last_collection(db: sqlite3.Connection) -> dict | None:
    """Manual checks do not replace a failed sample or authorize a retry."""
    row = db.execute(
        """SELECT seq, status, finished, payload, created FROM execution_runs
        WHERE job_id='triggers.refresh' AND source='trigger_sources'
          AND coalesce(json_extract(payload,'$.source_recheck'),0)=0
        ORDER BY seq DESC LIMIT 1"""
    ).fetchone()
    if not row:
        return None
    return {
        "seq": row[0],
        "status": row[1],
        "finished": row[2],
        "payload": json.loads(row[3]),
        "created": row[4],
    }


def latest_receipt(db: sqlite3.Connection) -> tuple[int, dict]:
    row = db.execute("""SELECT seq,result FROM execution_runs WHERE job_id='triggers.refresh'
        AND status IN ('succeeded','partial') AND reason IN
        ('trigger_sources_incomplete','trigger_sources_refreshed')
        ORDER BY seq DESC LIMIT 1""").fetchone()
    if not row:
        return 0, {}
    try:
        artifacts = json.loads(row[1] or "{}").get("artifacts") or {}
        checks = artifacts.get("source_checks", {})
        attempt = artifacts.get("source_recovery")
        return row[0], {
            p: {**c, "recovery": attempt} if type(attempt) is int else c
            for p, c in checks.items()
            if p in LABELS
            and isinstance(c, dict)
            and c.get("status") in ("available", "partial", "unavailable")
        }
    except (ValueError, AttributeError, TypeError):
        return 0, {}


def source_issues(checks: dict) -> list[dict]:
    issues = []
    for path, check in checks.items():
        if path not in LABELS or check["status"] == "available":
            continue
        unavailable = check["status"] == "unavailable"
        issues.append(
            {
                "id": "trigger.source." + path,
                "module_id": "triggers",
                "kind": "data_not_ready" if unavailable else "partial_coverage",
                "reason": LABELS[path]
                + (
                    "采集超时"
                    if check.get("reason") == "budget_exhausted"
                    else "采集失败"
                    if unavailable
                    else "只取得部分数据"
                )
                + "，相关规则可能漏报。请在飞书私聊发送 /tek 自检 核对。",
            }
        )
    return issues


def missing_disclosures(
    store: TriggerStore, now: datetime, snapshot: FactSnapshot | None, grace: timedelta
) -> int:
    """Check today's unconditional Q3 actions against real execution receipts."""
    if not snapshot or not snapshot.events:
        return 0
    missing = 0
    with store._connection() as db:
        db.execute("BEGIN")
        for item in store.active(db=db):
            spec = item["spec"]
            rule = spec.get("event", {})
            if rule.get("kind") != Q3_KIND or spec.get("condition"):
                continue
            for occurrence in event_occurrences(rule, snapshot, now):
                due = occurrence["due"]
                if due + grace > now or timestamp(item["updated_at"]) > due:
                    continue
                for action in spec["actions"]:
                    kind = action.get("kind")
                    if kind not in {"daily", "brief"}:
                        continue
                    linked = db.execute(
                        """SELECT 1 FROM trigger_actions a
                        JOIN execution_runs r ON r.id=a.run_id
                        WHERE a.owner=? AND a.number=? AND a.revision=?
                        AND a.occurrence_key=? AND a.kind=? AND r.job_id=?""",
                        (
                            item["owner"],
                            item["number"],
                            item["revision"],
                            occurrence["key"],
                            kind,
                            "reports." + kind,
                        ),
                    ).fetchone()
                    if not linked:
                        missing += 1
    return missing


def missing_payments(
    store: TriggerStore, config: dict, now: datetime, session: dict, grace: timedelta
) -> list[int]:
    """Compare *evidence*, never send from a stale snapshot or change a rule."""
    data = session.get("dividend_schedule") or {}
    if not isinstance(data, dict) or not isinstance(data.get("events", []), list):
        data = {}
    snapshot = FactSnapshot(
        as_of=now,
        observed_at=now,
        facts={PAYMENT: FactValue(value=data, status="partial")},
        wildcard_symbols=tuple(monitored_symbols(config)),
    )
    missing = []
    with store._connection() as db:
        db.execute("BEGIN")
        for item in store.active(db=db):
            spec = item["spec"]
            rule = spec.get("event", {})
            if (
                rule.get("kind") != "dividend.next_payment"
                or spec.get("condition")
                or not any(action.get("kind") == "daily" for action in spec["actions"])
            ):
                continue
            state = store.evaluation_state(item["owner"], item["number"], db=db)
            _, due = dividend_target(rule, state, snapshot, now)
            if (
                not due
                or due["due"] + grace > now
                or timestamp(item["updated_at"]) > due["due"]
            ):
                continue
            # A newer live observation can supersede the historical snapshot.
            try:
                saved = json.loads(state.get("event_state") or "{}")
            except (ValueError, TypeError):
                saved = {}
            if (
                saved.get("payment_date")
                and saved["payment_date"] != due["context"]["date"]
            ):
                continue
            action = db.execute(
                """SELECT 1 FROM trigger_actions a JOIN execution_runs r ON r.id=a.run_id WHERE a.owner=? AND a.number=?
                AND a.revision=? AND a.occurrence_key=? AND a.kind='daily' AND r.job_id='reports.daily'""",
                (item["owner"], item["number"], item["revision"], due["key"]),
            ).fetchone()
            if not action:
                missing.append(item["number"])
    return missing
