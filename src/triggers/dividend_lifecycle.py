"""Public dated dividend stages; pure selection and durable-plan projection."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date, datetime

from zoneinfo import ZoneInfo

KIND = "dividend.lifecycle"
PATH = "events." + KIND
STAGES = ("ex_date", "payment_date")
STAGE_NAMES = {"ex_date": "除权日", "payment_date": "派息日"}
ZONE = ZoneInfo("Asia/Shanghai")
DESCRIPTION = "公开除权/派息日状态变化（非券商实际到账）"
OVERLAP = "派息日可能与 #18 重叠；未修改或暂停 #18，请自行决定是否暂停。"


def normalize_event(event: dict) -> dict:
    from .models import clock

    if set(event) - {"kind", "stages", "symbols", "timezone", "notify_at"}:
        raise ValueError("dividend.lifecycle does not accept offsets or extra fields")
    if event.get("timezone", ZONE.key) != ZONE.key:
        raise ValueError("dividend.lifecycle requires Asia/Shanghai")
    stages = event.get("stages", list(STAGES))
    if (
        not isinstance(stages, list)
        or not stages
        or any(not isinstance(s, str) or s not in STAGES for s in stages)
    ):
        raise ValueError("stages must contain ex_date/payment_date")
    result = {
        "kind": KIND,
        "stages": [s for s in STAGES if s in stages],
        "timezone": ZONE.key,
        "notify_at": clock(event.get("notify_at", "09:50")),
    }
    if "symbols" in event:
        symbols = event["symbols"]
        if (
            not isinstance(symbols, list)
            or not symbols
            or any(
                not isinstance(s, str) or not s.strip() or len(s) > 64 for s in symbols
            )
        ):
            raise ValueError("lifecycle symbols must be a nonempty list")
        result["symbols"] = sorted(
            {s.strip().upper().replace(".", "-") for s in symbols}
        )
    return result


def _get(value, key, default=None):
    return (
        value.get(key, default)
        if isinstance(value, Mapping)
        else getattr(value, key, default)
    )


def _day(value):
    try:
        return date.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None


def targets(
    rule: dict, state: dict, snapshot, now: datetime, *, effective_since=None
) -> tuple[dict, list[dict]]:
    """Keep verified future plans on source failure, never invent cancellation.

    A successful source read with no matching row is not fresh confirmation.
    Cancellation evidence removes the corresponding saved plan without emitting
    an event. Missing clock-only snapshots keep plans explicitly unconfirmed.
    """
    from .models import timestamp

    today = now.astimezone(ZONE).date()
    floor = (
        max(today, timestamp(effective_since).astimezone(ZONE).date())
        if effective_since
        else today
    )
    resolver = getattr(snapshot, "resolve", None)
    fact = (
        resolver(PATH)
        if callable(resolver)
        else _get(snapshot, "facts", {}).get(PATH, {})
    )
    value = _get(fact, "value") or {}
    if not isinstance(value, Mapping):
        value = {}
    try:
        saved = json.loads(state.get("event_state") or "{}")
    except (ValueError, TypeError):
        saved = {}
    scope = rule.get("symbols")
    if scope is None:
        scope = _get(snapshot, "wildcard_symbols")
    if scope is None:
        scope = value.get("monitored_symbols", saved.get("monitored_symbols", []))
    scope = {str(s).upper().replace(".", "-") for s in scope}
    rows = [dict(r) for r in value.get("events", []) if isinstance(r, Mapping)]
    status = _get(fact, "status", "unknown")
    coverage = value.get("coverage", [])

    def code(row):
        return str(row.get("code", "")).upper().replace(".", "-")

    def key(row):
        return code(row), row.get("ex_date") or row.get("payment_date")

    def unavailable(row):
        checks = [
            c
            for c in coverage
            if c.get("code") == code(row) and c.get("source") == row.get("source")
        ]
        return status not in {"available", "partial"} or any(
            c.get("status") == "unavailable" for c in checks
        )

    plans = {}
    for row in saved.get("plans", []):
        if code(row) in scope:
            plans[key(row)] = {
                **row,
                "freshness": "unconfirmed",
                "verification": "source_unavailable"
                if unavailable(row)
                else "not_observed",
            }
    # Same source precedence as the established public next-payment selector;
    # publication dates outrank source priority, never fetch timestamps.
    rank = {
        "announcement": 0,
        "fund_distribution": 1,
        "hk_dividend_schedule": 1,
        "stored_corporate_action": 2,
        "yahoo_calendar": 3,
    }
    rows.sort(
        key=lambda r: (
            bool(r.get("published_at")),
            str(r.get("published_at") or ""),
            -rank.get(r.get("source"), 9),
        )
    )
    for row in rows:
        if code(row) not in scope or not any(_day(row.get(s)) for s in STAGES):
            continue
        if unavailable(row) or row.get("freshness") == "unconfirmed":
            continue
        if row.get("cancelled"):
            plans.pop(key(row), None)
            continue
        old = plans.get(key(row))
        if old and str(old.get("published_at") or "") > str(
            row.get("published_at") or ""
        ):
            continue
        plans[key(row)] = {
            **row,
            "code": code(row),
            "freshness": "observed",
            "verification": "observed",
            "last_verified_at": row.get("observed_at")
            or str(_get(fact, "observed_at") or ""),
        }
    plans = {
        k: r
        for k, r in plans.items()
        if any((_day(r.get(s)) or date.min) >= floor for s in rule["stages"])
    }
    events = {}
    for row in plans.values():
        for stage in rule["stages"]:
            day = _day(row.get(stage))
            if day is None or day < floor:
                continue
            event = {
                **row,
                "stage": stage,
                "stage_name": STAGE_NAMES[stage],
                "date": day.isoformat(),
                "ex_date": row.get("ex_date"),
                "payment_date": row.get("payment_date"),
                "cash": row.get("cash_per_share"),
                "currency": row.get("currency"),
                "source": row.get("source"),
                "payment_note": "" if row.get("payment_date") else "派息日待确认/缺少",
            }
            events[(day.isoformat(), row["code"], stage)] = event
    ordered = [events[k] for k in sorted(events)]
    target = {
        "monitored_symbols": sorted(scope),
        "plans": list(plans.values()),
        "events": ordered,
        "status": "pending" if ordered else "waiting_for_data",
    }
    hour, minute = map(int, rule["notify_at"].split(":"))
    occurrences = []
    for day in sorted({e["date"] for e in ordered}):
        members = [e for e in ordered if e["date"] == day]
        identity = "dividend:lifecycle:" + day
        occurrences.append(
            {
                "key": identity,
                "due": datetime.fromisoformat(day).replace(
                    hour=hour, minute=minute, tzinfo=ZONE
                ),
                "context": {
                    "kind": KIND,
                    "event_id": identity,
                    "date": day,
                    "title": DESCRIPTION,
                    "events": members,
                    "source": "public_dividend_schedule",
                },
            }
        )
    return target, occurrences


def event_text(row: dict) -> str:
    text = f"{row['code']} {row['stage_name']} {row['date']}"
    if row.get("cash") is not None:
        text += f" 每股 {row['cash']} {row.get('currency') or '币种未提供'}"
    if row.get("payment_note"):
        text += "；" + row["payment_note"]
    if row.get("freshness") == "unconfirmed":
        text += f"；本次未重新核实（{row['verification']}）"
    text += f"；来源 {row.get('source') or '未提供'}"
    if row.get("last_verified_at"):
        text += "；最后核实 " + str(row["last_verified_at"])
    return text
