"""One authenticated request may subscribe to several independently leased runs."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from uuid import uuid4

from ..core.execution import (
    ExecutionRuntime,
    JobSpec,
    ModuleDisabled,
    ModuleSpec,
    RunContext,
    RunResult,
)
from . import (
    ADMISSION_SECONDS,
    CONCURRENCY,
    FOREGROUND_SECONDS,
    MAX_SYMBOLS,
    TIMEOUT_SECONDS,
    Rejected,
)
from .contracts import result, validate_request
from .identity import identify
from .reports import Reports
from .runner import ExportRunner, check_budget
from .snapshots import Snapshots, select, utcnow

JOB = "valuation.export"


class ValuationJobs:
    def __init__(
        self,
        runtime: ExecutionRuntime,
        runner: ExportRunner,
        *,
        transport=None,
        allowed=lambda chat: False,
    ):
        self.runtime, self.store, self.runner = runtime, runtime.store, runner
        self.snapshots = Snapshots(self.store, runner.root)
        with self.store.connection() as db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS valuation_jobs(
                id TEXT PRIMARY KEY,scope TEXT NOT NULL,message TEXT NOT NULL,
                args TEXT NOT NULL,submitted TEXT NOT NULL,cancelled INTEGER DEFAULT 0,
                UNIQUE(scope,message,args));
              CREATE TABLE IF NOT EXISTS valuation_followups(
                job TEXT PRIMARY KEY, origin TEXT NOT NULL, queued INTEGER DEFAULT 0);
              CREATE INDEX IF NOT EXISTS valuation_pending ON valuation_followups(queued);
              CREATE TABLE IF NOT EXISTS valuation_items(
                job TEXT NOT NULL,symbol TEXT NOT NULL,refresh INTEGER NOT NULL,run TEXT,
                PRIMARY KEY(job,symbol));
              CREATE INDEX IF NOT EXISTS valuation_shared ON valuation_items(symbol,refresh,run);
              CREATE INDEX IF NOT EXISTS valuation_run ON valuation_items(run);
            """)
        self.reports = Reports(self, transport, allowed)
        runtime.lane_workers["valuation"] = CONCURRENCY
        runtime.register(
            ModuleSpec(
                "valuation",
                (
                    JobSpec(
                        JOB,
                        self._work,
                        lane="valuation",
                        timeout_seconds=TIMEOUT_SECONDS,
                    ),
                    *self.reports.specs(),
                ),
            )
        )

    def _subscribed(self, run: str, occurrence: str | None = None) -> bool:
        with self.store.connection() as db:
            if (
                occurrence
                and not db.execute(
                    "SELECT 1 FROM trigger_actions a "
                    "JOIN trigger_occurrences o USING(owner,number,occurrence_key) "
                    "JOIN trigger_definitions d USING(owner,number) "
                    "WHERE a.occurrence_key=? AND a.state='pending' "
                    "AND d.state='active' AND d.revision=a.revision "
                    "AND json_extract(o.context,'$.valuation_hit.evaluation_run_id')=?",
                    (occurrence, run),
                ).fetchone()
            ):
                return False
            return bool(
                db.execute(
                    "SELECT 1 FROM valuation_items i JOIN valuation_jobs j ON i.job=j.id "
                    "WHERE i.run=? AND j.cancelled=0 LIMIT 1",
                    (run,),
                ).fetchone()
            )

    def _work(self, payload: dict, context: RunContext) -> RunResult:
        deadline = time.monotonic() + TIMEOUT_SECONDS
        scope, symbol = payload["scope"], payload["symbol"]
        run = context.run_id

        def cancelled():
            return context.cancel_event.is_set() or not self._subscribed(
                run, payload.get("occurrence_id")
            )

        def check():
            check_budget(deadline, cancelled)

        try:
            check()
            context.progress("validation")
            fingerprint = self.runner.fingerprint()
            profile_id = payload.get("profile_id")
            profile = None
            if profile_id is not None:
                saved = self.snapshots.profiles.load(
                    scope, profile_id, prepared="occurrence_id" in payload
                )
                if (
                    "occurrence_id" in payload
                    and saved["profile_hash"] != payload["profile_hash"]
                ):
                    raise Rejected("profile_mismatch")
                from .profiles import PROFILE_MODELS

                if saved["model_version"] != PROFILE_MODELS.get(fingerprint.partition(":")[0]):
                    raise Rejected("profile_mismatch")
                profile = saved["requested"]
            elif not payload["refresh"] and not payload.get("filing"):
                cached = self.snapshots.latest(scope, symbol, fingerprint, utcnow())
                if cached:
                    check()
                    return RunResult(artifacts=cached)
            snapshot = uuid4().hex
            check()
            if not context.mark_side_effect("calculation"):
                raise Rejected("cancelled", "calculation")
            receipt = self.runner.export(
                symbol,
                snapshot,
                payload["refresh"],
                deadline,
                cancelled,
                profile=profile,
            )
            context.progress("validation")
            check()
            if self.runner.fingerprint() != fingerprint:
                raise Rejected("version_mismatch")
            view = self.snapshots.publish(
                scope,
                run,
                snapshot,
                fingerprint,
                receipt,
                check,
                profile_id=profile_id,
                occurrence_id=payload.get("occurrence_id"),
            )
            return RunResult(artifacts=view)
        except Rejected as exc:
            return RunResult(
                "failed", str(exc), {"state": exc.state, "error": exc.error}
            )

    def submit(
        self,
        scope: str,
        message: str,
        args: dict,
        *,
        profile_id: str | None = None,
        filing: bool = False,
    ) -> str:
        """The admission transaction only links authenticated requests to runs."""
        deadline = time.monotonic() + ADMISSION_SECONDS
        args = validate_request(args)
        if not scope or not message or args["op"] != "get":
            raise Rejected("denied", "permission")
        entries = [identify(s, args["product"]) for s in args["symbols"]]
        symbols = [
            e.get("identity", {}).get("symbol", e["requested"].upper()) for e in entries
        ]
        if len(set(symbols)) != len(symbols):
            raise Rejected("duplicate_symbol", "parse")
        if profile_id is not None:
            saved = self.snapshots.profiles.load(scope, profile_id)
            if symbols != [saved["identity"]["symbol"]] or args["refresh"]:
                raise Rejected("profile_mismatch")
            args["profile_id"] = profile_id
        if filing:
            # A new filing invalidates the valuation, not unexpired public source receipts.
            # Keep this admission distinct from an ordinary in-flight cached query.
            args["filing"] = True
        encoded = json.dumps(args, sort_keys=True)
        with self.store.connection() as db:
            # The shared store normally waits up to 10s for a writer. Restore
            # its connection setting before returning the borrowed handle.
            previous_timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
            wait_ms = max(0, int((deadline - time.monotonic()) * 1000))
            try:
                db.execute(f"PRAGMA busy_timeout={wait_ms}")
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                raise Rejected("admission_busy", "admission") from None
            finally:
                db.execute(f"PRAGMA busy_timeout={previous_timeout}")
            previous = db.execute(
                "SELECT id FROM valuation_jobs WHERE scope=? AND message=? AND args=?",
                (scope, message, encoded),
            ).fetchone()
            if previous:
                return previous[0]
            prior = db.execute(
                "SELECT symbol FROM valuation_items i JOIN valuation_jobs j ON i.job=j.id "
                "WHERE j.scope=? AND j.message=?",
                (scope, message),
            ).fetchall()
            if len(set(symbols).union(row[0] for row in prior)) > MAX_SYMBOLS:
                raise Rejected("symbol_limit", "permission")
            job = uuid4().hex
            db.execute(
                "INSERT INTO valuation_jobs(id,scope,message,args,submitted) VALUES (?,?,?,?,?)",
                (job, scope, message, encoded, utcnow().isoformat()),
            )
            for symbol, entry in zip(symbols, entries):
                run = None
                refresh = args["refresh"]
                if "identity" in entry:
                    # Same original message never retries a terminal result. Other
                    # messages share only live, still subscribed computations.
                    row = db.execute(
                        """
                       SELECT i.run FROM valuation_items i JOIN valuation_jobs j ON i.job=j.id
                       JOIN execution_runs r ON r.id=i.run
                       WHERE j.scope=? AND i.symbol=? AND i.refresh=? AND
                         json_extract(j.args,'$.occurrence_id') IS NULL AND
                         json_extract(j.args,'$.profile_id') IS ? AND
                         coalesce(json_extract(j.args,'$.filing'),0)=? AND
                         (j.message=? OR (j.cancelled=0 AND r.status IN ('queued','running')))
                       ORDER BY (j.message=?) DESC LIMIT 1""",
                        (scope, symbol, refresh, profile_id, filing, message, message),
                    ).fetchone()
                    run = (
                        row[0]
                        if row
                        else self.store.submit(
                            JOB,
                            {
                                "scope": scope,
                                "symbol": symbol,
                                "refresh": refresh,
                                "profile_id": profile_id,
                                **({"filing": True} if filing else {}),
                            },
                            source="filing" if filing else "feishu",
                            db=db,
                        )
                    )
                db.execute(
                    "INSERT INTO valuation_items VALUES (?,?,?,?)",
                    (job, symbol, refresh, run),
                )
            if time.monotonic() >= deadline:
                raise Rejected("admission_busy", "admission")
        self.runtime.wake()
        return job

    def query(
        self,
        scope: str,
        request_id: str,
        args: dict,
        message: str,
        *,
        profile_id: str | None = None,
    ) -> dict:
        args = validate_request(args)
        if args["op"] == "get":
            until = time.monotonic() + FOREGROUND_SECONDS
            try:
                job = self.submit(scope, message, args, profile_id=profile_id)
            except ModuleDisabled:
                raise Rejected("denied", "permission", "估值任务入口已停用。") from None
            for run in self._runs(scope, job)[1]:
                remaining = until - time.monotonic()
                if (
                    run["status"] in ("queued", "running")
                    and remaining > 0
                    and self.runtime.running
                ):
                    try:
                        self.runtime.wait(run["id"], timeout=remaining)
                    except TimeoutError:
                        break
        else:
            job = args["job_id"]
        record, runs = self._runs(scope, job, args["op"] == "cancel")
        options = json.loads(record["args"])
        if record["cancelled"]:
            return result(request_id, "cancelled", {}, job_id=job)
        saved = {}
        if "profile_id" in options:
            saved = self.snapshots.profiles.load(
                scope, options["profile_id"], prepared="occurrence_id" in options
            )
            options["op"] = "evaluate"
        active = [r for r in runs if r["status"] in ("queued", "running")]
        if active:
            if args["op"] == "get":
                from .completion import subscribe

                if subscribe(self, job, message):
                    saved["notify_on_completion"] = True
            running = next((r for r in active if r["status"] == "running"), None)
            data = {
                **saved,
                "stage": running["stage"] if running else "queued",
                "submitted_at": record["submitted"],
                "elapsed_seconds": (
                    utcnow() - datetime.fromisoformat(record["submitted"])
                ).total_seconds(),
                "completed_symbols": len(options["symbols"]) - len(active),
                "total_symbols": len(options["symbols"]),
                "request": options,
                "limits": {
                    "accept_seconds": ADMISSION_SECONDS,
                    "foreground_seconds": FOREGROUND_SECONDS,
                    "timeout_seconds": TIMEOUT_SECONDS,
                    "concurrency": CONCURRENCY,
                    "max_symbols": MAX_SYMBOLS,
                },
            }
            return result(
                request_id, "running" if running else "queued", data, job_id=job
            )
        items = []
        for raw in options["symbols"]:
            # Oil-triggered and pre-product jobs store stock symbols without product.
            item = identify(raw, options.get("product", "stock"))
            if "identity" in item:
                run = next(r for r in runs if r["symbol"] == item["identity"]["symbol"])
                artifacts = (json.loads(run["result"]) if run["result"] else {}).get(
                    "artifacts"
                )
                if run["reason"] == "owner_offline":
                    artifacts = self.snapshots.recover(scope, run["id"])
                if artifacts and "snapshot_id" in artifacts:
                    item.update(select(artifacts, options))
                elif artifacts and "error" in artifacts:
                    item.update(artifacts)
                else:
                    exc = Rejected(
                        run["reason"]
                        if run["reason"] in ("timeout", "cancelled")
                        else "execution_unknown",
                        "calculation",
                    )
                    item.update(state=exc.state, error=exc.error)
            items.append(item)
        states = {i["state"] for i in items}
        state = items[0]["state"] if len(states) == 1 else "partial"
        data = {"items": items, "request": options, **saved}
        if saved and "snapshot_id" in items[0]:
            if (
                items[0].get("profile_id") != saved["profile_id"]
                or items[0].get("profile_hash") != saved["profile_hash"]
            ):
                raise Rejected("profile_mismatch")
            data["effective_overrides"] = items[0].pop("effective_overrides")
            data["evidence_ref"] = items[0]["evidence_ref"]
        if "needs_clarification" in states:
            data.update(
                question=next(
                    (
                        i["error"]["message"]
                        for i in items
                        if i.get("reference") and i["state"] == "needs_clarification"
                    ),
                    "请确认股票代码和股类。",
                ),
                choices=[c for i in items for c in i.get("candidates", [])],
            )
        return result(
            request_id,
            state,
            data,
            items[0].get("error") if len(states) == 1 else None,
            job,
            list(dict.fromkeys(w for i in items for w in i.get("warnings", []))),
        )

    def _runs(self, scope: str, job: str, cancel: bool = False) -> tuple[dict, list]:
        orphaned = []
        with self.store.connection() as db:
            if cancel:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM valuation_jobs WHERE id=? AND scope=?", (job, scope)
            ).fetchone()
            if not row:
                raise Rejected("job_not_found", "permission")
            record = dict(row)
            runs = db.execute(
                "SELECT r.*,i.symbol FROM valuation_items i JOIN execution_runs r ON i.run=r.id "
                "WHERE i.job=?",
                (job,),
            ).fetchall()
            active = [r["id"] for r in runs if r["status"] in ("queued", "running")]
            if cancel and active and not record["cancelled"]:
                db.execute("UPDATE valuation_jobs SET cancelled=1 WHERE id=?", (job,))
                db.execute("DELETE FROM valuation_followups WHERE job=? AND queued=0", (job,))
                record["cancelled"] = 1
                for run in active:
                    if not db.execute(
                        "SELECT 1 FROM valuation_items i JOIN valuation_jobs j ON i.job=j.id "
                        "WHERE i.run=? AND j.cancelled=0 LIMIT 1",
                        (run,),
                    ).fetchone():
                        orphaned.append(run)
        for run in orphaned:
            self.runtime.cancel(run)
        return record, runs
