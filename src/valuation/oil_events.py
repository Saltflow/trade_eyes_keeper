"""Bridge a consumed oil occurrence to one fresh run and its full report.

Both transitions use the trigger writer's transaction. Never wait for the
executor, invoke the engine, or read an export file on the trigger lane.
"""

from __future__ import annotations

import json
from datetime import datetime
from uuid import uuid4

from ..core.execution import TERMINAL, ModuleDisabled
from . import Rejected
from .jobs import JOB
from .snapshots import select
from .triggers import _scope


def _enqueue(db, execution, row, hit: dict, now: datetime) -> None:
    if not execution.is_registered("valuation"):
        raise Rejected("engine_unavailable")
    occurrence = hit["occurrence_id"]
    scope = _scope(row["owner"], row["chat"], occurrence)
    symbol = hit["identity"]["symbol"]
    profile = hit["profile_ref"] or {}
    payload = {
        "scope": scope,
        "symbol": symbol,
        "refresh": True,
        "occurrence_id": occurrence,
        "profile_id": profile.get("profile_id"),
        "profile_hash": profile.get("profile_hash"),
    }
    run = execution.store.submit(
        JOB, payload, request_id=occurrence, source="oil_price", db=db
    )
    job = uuid4().hex
    args = {
        "op": "get",
        "symbols": [symbol],
        "refresh": True,
        "occurrence_id": occurrence,
    }
    if profile:
        args["profile_id"] = profile["profile_id"]
    db.execute(
        "INSERT INTO valuation_jobs(id,scope,message,args,submitted) VALUES(?,?,?,?,?)",
        (job, scope, occurrence, json.dumps(args), now.isoformat()),
    )
    db.execute("INSERT INTO valuation_items VALUES(?,?,1,?)", (job, symbol, run))
    hit.update(evaluation_job_id=job, evaluation_run_id=run)


def _finish(hit: dict, run) -> None:
    if not run:
        raise Rejected("execution_receipt_missing")
    result = json.loads(run["result"] or "{}")
    view = result.get("artifacts") or {}
    if run["status"] != "succeeded":
        code = (view.get("error") or {}).get("code")
        reason = run["reason"]
        raise Rejected(
            code
            or (
                reason
                if reason
                in ("owner_offline", "timeout", "cancelled", "module_disabled")
                else "execution_unknown"
            )
        )
    if (
        view["identity"]["symbol"] != hit["identity"]["symbol"]
        or view["currency"] != hit["identity"]["currency"]
        or view["cache_hit"] is not False
        or view.get("profile_hash") != (hit["profile_ref"] or {}).get("profile_hash")
        or view.get("profile_id") != (hit["profile_ref"] or {}).get("profile_id")
    ):
        raise Rejected("invalid_package")
    item = select(view, {})
    hit.update(
        snapshot_ref={
            k: item[k]
            for k in (
                "snapshot_id",
                "published_at",
                "generated_at",
                "quote_as_of",
                "envelope_sha256",
                "model_version",
            )
        },
        gaps=item["gaps"],
        result_state=item["state"],
        scenarios={
            name: row["hurdle_prices_quote"] for name, row in item["scenarios"].items()
        },
        realized_prices=view.get("realized_prices", {}),
    )
    if item["state"] == "unvalued":
        hit["failure"] = "unvalued"


def advance_oil_events(db, execution, now: datetime) -> None:
    rows = db.execute("""
        SELECT o.*,v.chat FROM trigger_actions a
        JOIN trigger_occurrences o USING(owner,number,occurrence_key)
        JOIN valuation_lines v USING(owner,number)
        JOIN trigger_definitions d USING(owner,number)
        WHERE a.state='pending' AND a.cancel_requested=0
        AND d.state='active' AND d.revision=a.revision
        AND json_extract(o.context,'$.valuation_hit.result_state')='waiting'
    """).fetchall()
    for row in rows:
        context = json.loads(row["context"])
        hit = context["valuation_hit"]
        try:
            if run_id := hit.get("evaluation_run_id"):
                run = db.execute(
                    "SELECT status,reason,result FROM execution_runs "
                    "WHERE id=? AND job_id=? AND request_id=?",
                    (run_id, JOB, row["occurrence_key"]),
                ).fetchone()
                if run and run["status"] not in TERMINAL:
                    continue
                _finish(hit, run)
            else:
                _enqueue(db, execution, row, hit, now)
        except Rejected as exc:
            hit.update(result_state="failed", failure=exc.error["code"])
        except ModuleDisabled:
            hit.update(result_state="failed", failure="module_disabled")
        except (KeyError, ValueError, TypeError, AttributeError):
            hit.update(result_state="failed", failure="invalid_receipt")
        if hit["result_state"] != "waiting":
            hit["settled_at"] = now.isoformat()
        db.execute(
            "UPDATE trigger_occurrences SET context=? WHERE owner=? AND number=? AND occurrence_key=?",
            (json.dumps(context), row["owner"], row["number"], row["occurrence_key"]),
        )
