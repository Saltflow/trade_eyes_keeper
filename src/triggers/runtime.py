"""Finite trigger jobs on the shared executor; no additional daemon or pool."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from ..core.config_store import DEFAULT_CONFIG_PATH
from ..core.execution import TERMINAL, JobSpec, ModuleSpec, RunResult
from ..core.report_execution import (
    REPORT_JOB_IDS,
    _settings_snapshot,
    build_report_payload,
    register_report_jobs,
    runtime_path,
)
from . import TriggerEvaluator, TriggerStore, collect_dependencies
from .dividend_lifecycle import KIND as LIFECYCLE_KIND
from .dividend_lifecycle import event_text
from .dividend_lifecycle import targets as lifecycle_targets
from .evaluator import dividend_target, event_occurrences
from .facts import FactSnapshot, load_trigger_facts, monitored_symbols
from .models import condition_summary, timestamp
from .schedule import due_times
from .self_check import evaluation_counts
from .source_health import (
    DISCLOSURES,
    LABELS,
    PAYMENT,
    last_collection,
    missing_disclosures,
    missing_payments,
    source_checks,
)
from .valuation_bindings import audience

logger = logging.getLogger(__name__)


class TriggerRuntime:
    MODULE = "triggers"
    POLL_SECONDS = 30
    SLOW_SECONDS = 300
    # Allow one full existing refresh job timeout before declaring a missed task.
    SOURCE_TIMEOUT_SECONDS = 600

    # One normal timer tick for transient failures, then one slow refresh
    # interval for upstream throttling. A new scheduled sample supersedes both.
    RECOVERY_DELAYS = (POLL_SECONDS, SLOW_SECONDS)

    def __init__(
        self,
        config,
        execution,
        *,
        config_path=DEFAULT_CONFIG_PATH,
        config_provider=None,
        fact_loader=None,
        clock=None,
    ):
        if runtime_path(config).resolve() != execution.store.path.resolve():
            raise ValueError("triggers and executor must share configured SQLite")
        self.execution = execution
        self.store = TriggerStore(execution.store.path)
        self.evaluator = TriggerEvaluator(self.store)
        self.config = copy.deepcopy(config)
        self.config_path = config_path
        self.config_provider = config_provider or (lambda: self.config)
        self.fact_loader = fact_loader or load_trigger_facts
        self.option_runner = None
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self.started = False
        self.last_evaluated_at = None
        self.last_error = ""
        self._pending_run = None
        self._dirty = True
        self._last_data_poll = None
        self._pending_due = None
        self._pending_oil = None
        self._last_oil_poll = None
        self._snapshot = None
        self._slow_key = None
        self._slow_at = None
        self._slow_snapshot = None
        self._slow_loaded_key = None
        self._refresh_pending = None
        self._payment_session = None
        self.execution.bind_lifecycle(self.MODULE, self._lifecycle)
        self.execution.register(
            ModuleSpec(
                id=self.MODULE,
                version="1",
                jobs=(
                    JobSpec(
                        id="triggers.evaluate",
                        handler=self._evaluate,
                        lane="trigger_evaluation",
                        concurrency_key="triggers.evaluate",
                        timeout_seconds=600,
                        recovery="unknown",
                    ),
                    JobSpec(
                        id="triggers.refresh",
                        handler=self._refresh_slow,
                        lane="trigger_sources",
                        concurrency_key="triggers.refresh",
                        timeout_seconds=self.SOURCE_TIMEOUT_SECONDS,
                        recovery="unknown",
                    ),
                    JobSpec(
                        id="triggers.oil",
                        handler=self._oil,
                        lane="trigger_oil",
                        concurrency_key="triggers.oil",
                        timeout_seconds=60,
                        recovery="unknown",
                    ),
                    JobSpec(
                        id="triggers.due",
                        handler=self._due,
                        lane="trigger_clock",
                        concurrency_key="triggers.due",
                        timeout_seconds=60,
                        recovery="unknown",
                    ),
                ),
            )
        )

    def start(self):
        state = self.execution.module_status(self.MODULE)
        if state and state["enabled"]:
            self.execution.enable(self.MODULE)

    def _lifecycle(self, enabled):
        with self._lock:
            self.started = bool(enabled)
            if not enabled:
                self.execution.cancel_timer("triggers:poll")
                return
        # RuntimeService calls start only after exclusive process/host admission.
        self.store.recover_submitting(now=self.clock())
        self.kick()

    def kick(self):
        """A cheap wake hint from CRUD; tables remain the source of truth."""
        with self._lock:
            self._dirty = True
            if not self.started:
                return
            self.execution.add_timer(
                "triggers:poll",
                self.clock(),
                self._timer,
                module_id=self.MODULE,
            )

    def _arm(self):
        with self._lock:
            if not self.started:
                return
            now = self.clock()
            deadline = now + timedelta(seconds=self.POLL_SECONDS)
            due = self.evaluator.next_deadline(now, self._snapshot)
            if due is not None:
                deadline = min(deadline, due)
            self.execution.add_timer(
                "triggers:poll", deadline, self._timer, module_id=self.MODULE
            )

    def _timer(self):
        try:
            self.reconcile()
            active = self.store.active()
            now = self.clock()
            due_work = self._has_unseen_due(active, now)
            if due_work or self._has_pending():
                with self._lock:
                    old_due = (
                        self.execution.store.get(self._pending_due)
                        if self._pending_due
                        else None
                    )
                    if old_due is None or old_due["status"] in TERMINAL:
                        self._pending_due = self.execution.submit(
                            "triggers.due",
                            {},
                            request_id="due:" + uuid4().hex,
                            source="trigger_timer",
                        )
            dependencies = set().union(
                *(
                    collect_dependencies(item["spec"])
                    for item in active
                    if "series" not in item.get("valuation_binding", {})
                )
            )
            config = self.config_provider()
            scheduled = (config.get("scheduler") or {}).get(
                "data_collection_mode"
            ) == "three_daily"
            slot = None
            if scheduled:
                from ..personal_monitor.tasks import market_deadlines

                slot, _ = market_deadlines(config, now)
            if self._oil_paths(active, now):
                self._schedule_oil(now, scheduled, slot)
            interval = (
                self.POLL_SECONDS
                if any(path.startswith(("quotes.", "options.")) for path in dependencies)
                else self.SLOW_SECONDS
            )
            work = bool(dependencies) and (
                self._dirty
                or self._last_data_poll is None
                or (now - self._last_data_poll).total_seconds() >= interval
            )
            collect = slot is not None and slot != self._last_data_poll
            if scheduled:
                work = bool(dependencies) and (collect or self._dirty)
            if scheduled and not collect and dependencies.intersection(LABELS):
                self._recover_sources(config, now, dependencies)
            # Do not create durable execution rows for empty/future-only polls.
            if work:
                with self._lock:
                    old = (
                        self.execution.store.get(self._pending_run)
                        if self._pending_run
                        else None
                    )
                    if old is None or old["status"] in TERMINAL:
                        payload = {}
                        request_id = "poll:" + uuid4().hex
                        if scheduled:
                            payload = {"cached_only": True}
                            if collect:
                                payload = {"collection_slot": slot.isoformat()}
                                request_id = "collection:" + slot.isoformat()
                        self._pending_run = self.execution.submit(
                            "triggers.evaluate",
                            payload,
                            request_id=request_id,
                            source="scheduled_data_collection"
                            if collect
                            else "trigger_timer",
                        )
                        if collect or not scheduled:
                            self._last_data_poll = slot if scheduled else now
                        self._dirty = False
        except Exception as exc:  # noqa: BLE001 - one provider cannot kill the host
            self.last_error = type(exc).__name__
            logger.warning("Trigger timer unavailable: %s", self.last_error)
        finally:
            self._arm()

    @staticmethod
    def _oil_paths(active, now):
        return {
            rule["condition"]["field"]
            for item in active
            if "series" in (rule := item.get("valuation_binding", {}))
            and not item.get("oil_consumed")
            and timestamp(rule["effective_at"]) <= now < timestamp(rule["expires_at"])
        }

    def _schedule_oil(self, now, scheduled, slot):
        # Same timer and user-approved slots, independent lane and deduplication.
        with self._lock:
            last = self._last_oil_poll
            if scheduled:
                if slot is None or slot == last:
                    return
            elif last and (now - last).total_seconds() < self.POLL_SECONDS:
                return
            old = (
                self.execution.store.get(self._pending_oil) if self._pending_oil else None
            )
            if old and old["status"] not in TERMINAL:
                return
            self._pending_oil = self.execution.submit(
                "triggers.oil", {"collection_slot": slot.isoformat() if slot else None},
                request_id="oil:" + (slot.isoformat() if slot else uuid4().hex),
                source="trigger_timer",
            )
            self._last_oil_poll = slot or now

    def _oil(self, payload, ctx):
        config = self.config_provider()
        if runtime_path(config).resolve() != self.execution.store.path.resolve():
            return RunResult("skipped", "database_changed")
        now, slot = self.clock(), payload.get("collection_slot")
        from ..valuation.triggers import _sampling

        sampling = _sampling(config, now)
        if sampling["mode"] == "three_daily":
            from ..personal_monitor.tasks import market_deadlines

            eligible, _ = market_deadlines(config, now)
            if not eligible or eligible.isoformat() != slot:
                return RunResult("skipped", "collection_slot_no_longer_due")
        elif slot:
            return RunResult("skipped", "collection_mode_changed")
        active = self.store.active()
        paths = self._oil_paths(active, now)
        if not paths or ctx.cancel_event.is_set():
            return RunResult("skipped", "oil_not_due")
        snapshot = self.fact_loader(
            paths, config, as_of=now, clock=self.clock, budget_seconds=30,
            cancelled=ctx.cancel_event.is_set,
        )
        if ctx.cancel_event.is_set():
            return RunResult("skipped", "oil_cancelled")
        self.evaluator.evaluate(
            snapshot, now=self.clock(), collection_slot=slot, oil_only=True,
            oil_sampling=sampling,
        )
        self._submit_pending(config)
        return RunResult("succeeded", "oil_evaluated")

    def _has_pending(self):
        with self.store._connection() as db:
            return bool(
                db.execute(
                    "SELECT 1 FROM trigger_actions "
                    "WHERE state='pending' AND kind IN ('daily','brief') LIMIT 1"
                ).fetchone()
            )

    def _has_unseen_due(self, active, now):
        with self.store._connection() as db:
            for item in active:
                spec = item["spec"]
                if "valuation_binding" in item:
                    if now >= timestamp(item["valuation_binding"]["expires_at"]):
                        state = self.store.evaluation_state(
                            item["owner"], item["number"], db=db
                        )
                        if spec["match_policy"] != "once" or not state["fired_once"]:
                            return True
                    continue
                if "schedule" in spec:
                    keys = [
                        "schedule:" + due.isoformat()
                        for due in due_times(spec["schedule"], now, effective_since=item["updated_at"])
                    ]
                elif spec.get("event", {}).get("kind") == "dividend.next_payment":
                    state = self.store.evaluation_state(
                        item["owner"], item["number"], db=db
                    )
                    target, occurrence = dividend_target(
                        spec["event"], state, self._snapshot, now
                    )
                    if target["status"] == "missed":
                        return True
                    keys = (
                        [occurrence["key"]]
                        if occurrence and occurrence["due"] <= now
                        else []
                    )
                elif spec.get("event", {}).get("kind") == LIFECYCLE_KIND:
                    state = self.store.evaluation_state(
                        item["owner"], item["number"], db=db,
                    )
                    if spec["match_policy"] == "once" and state["fired_once"]:
                        continue
                    _, pending = lifecycle_targets(
                        spec["event"], state, self._snapshot, now,
                        effective_since=item["updated_at"],
                    )
                    keys = [o["key"] for o in pending if o["due"] <= now]
                elif "event" in spec and self._snapshot is not None:
                    keys = [
                        event["key"]
                        for event in event_occurrences(
                            spec["event"], self._snapshot, now
                        )
                    ]
                else:
                    continue
                for key in keys:
                    if not db.execute(
                        "SELECT 1 FROM trigger_occurrences WHERE owner=? AND number=? AND occurrence_key=?",
                        (item["owner"], item["number"], key),
                    ).fetchone():
                        return True
        return False

    def _load_facts(self, config, dependencies, *, cancelled=None, refresh=True):
        from .snapshots import load_report_snapshot

        now = self.clock()
        session = load_report_snapshot(config)
        self._payment_session = {"dividend_schedule": session.get("dividend_schedule")}
        fast = {path for path in dependencies if path.startswith("quotes.")}
        slow = {p for p in dependencies - fast if not p.startswith("options.")}
        key = self._facts_key(slow, config, session)
        if slow and refresh:
            with self._lock:
                current = (
                    self.execution.store.get(self._refresh_pending)
                    if self._refresh_pending
                    else None
                )
                if (
                    self._slow_key != key
                    or self._slow_at is None
                    or (now - self._slow_at).total_seconds() >= self.SLOW_SECONDS
                ) and (current is None or current["status"] in TERMINAL):
                    self._slow_key, self._slow_at = key, now
                    self._refresh_pending = self.execution.submit(
                        "triggers.refresh",
                        {"dependencies": sorted(slow), "key": key},
                        request_id="refresh:" + uuid4().hex,
                        source="trigger_sources",
                    )
        snapshot = (
            self.fact_loader(
                fast,
                config,
                as_of=self.clock(),
                session=session,
                clock=self.clock,
                budget_seconds=30,
                cancelled=cancelled,
            )
            if fast and refresh
            else copy.deepcopy(self._snapshot)
            if not refresh and self._snapshot is not None
            else FactSnapshot(as_of=self.clock(), observed_at=self.clock())
        )
        if not refresh:
            snapshot.options = {}
            snapshot.facts = {
                k: v for k, v in snapshot.facts.items() if k.startswith("quotes.")
            }
            snapshot.events = []
        with self._lock:
            slow_snapshot = (
                self._slow_snapshot if self._slow_loaded_key == key else None
            )
        if slow and slow_snapshot:
            # Fresh realtime paths win; source clocks of cached facts stay intact.
            snapshot.facts = {
                **slow_snapshot.facts,
                **{
                    key: value
                    for key, value in snapshot.facts.items()
                    if key.startswith("quotes.")
                },
            }
            snapshot.events = list(slow_snapshot.events)
        snapshot.wildcard_symbols = tuple(monitored_symbols(config))
        return snapshot

    @staticmethod
    def _facts_key(dependencies, config, session):
        alert_path = Path(
            (config.get("alerts") or {}).get("config_path")
            or Path(__file__).resolve().parents[2] / "config" / "alerts.yaml"
        )
        try:
            alerts = (
                hashlib.sha256(alert_path.read_bytes()).hexdigest()
                if alert_path.stat().st_size <= 1024 * 1024
                else str(alert_path.stat().st_mtime_ns)
            )
        except OSError:
            alerts = "unavailable"
        return hashlib.sha256(
            json.dumps(
                [
                    sorted(dependencies),
                    monitored_symbols(config),
                    session.get("_fact_metadata", {}),
                    _settings_snapshot(config),
                    alerts,
                ],
                sort_keys=True,
                default=str,
            ).encode()
        ).hexdigest()

    def _active_slow_dependencies(self) -> set[str]:
        return {
            path
            for item in self.store.active()
            if "series" not in item.get("valuation_binding", {})
            for path in collect_dependencies(item["spec"])
            if not path.startswith(("quotes.", "options."))
        }

    def _last_collection(self):
        with self.execution.store.connection() as db:
            return last_collection(db)

    def _recover_sources(self, config, now, dependencies):
        """Resume a failed event scan from its receipt, including after restart."""
        from .facts import LOCAL_ZONE
        from .snapshots import load_report_snapshot

        row = self._last_collection()
        if not row or not row["finished"]:
            return
        failed = row["status"] in {"partial", "failed", "unknown"}
        if not failed and (row["status"] != "succeeded" or PAYMENT not in dependencies):
            return
        parent = row["payload"]
        attempt = parent.get("source_recovery", 0)
        if not 0 <= attempt < len(self.RECOVERY_DELAYS):
            return
        if now.timestamp() - row["finished"] < self.RECOVERY_DELAYS[attempt]:
            return
        original = parent.get("sample_time", row["created"])
        if datetime.fromtimestamp(original, LOCAL_ZONE).date() != now.astimezone(
            LOCAL_ZONE
        ).date():
            return
        slow = {p for p in dependencies if not p.startswith("quotes.")}
        if sorted(slow) != parent["dependencies"]:
            return
        if not failed and not missing_payments(
            self.store, config, now, self._payment_session or {},
            timedelta(seconds=self.SOURCE_TIMEOUT_SECONDS),
        ):
            return
        session = load_report_snapshot(config)
        key = self._facts_key(slow, config, session)
        if parent["key"] != key:
            return
        payload = {
            **parent,
            "source_recovery": attempt + 1,
            "parent_seq": row["seq"],
            "sample_time": original,
        }
        self._refresh_pending = self.execution.submit(
            "triggers.refresh", payload,
            request_id=f"source_recovery:{row['seq']}", source="trigger_sources",
        )

    def _current_recovery(self, payload):
        from .facts import LOCAL_ZONE

        latest = self._last_collection()
        return bool(
            latest
            and latest["payload"] == payload
            and latest["status"] == "running"
            and datetime.fromtimestamp(payload["sample_time"], LOCAL_ZONE).date()
            == self.clock().astimezone(LOCAL_ZONE).date()
        )

    def _refresh_slow(self, payload, ctx):
        from .snapshots import load_report_snapshot

        # A manual source check uses the real worker and receipt, never quote
        # collection, action evaluation, or replacement of a scheduled sample.
        recheck = payload.get("source_recheck") is True
        recovering = bool(payload.get("source_recovery")) and not recheck
        fresh = recheck or recovering
        admitted = 0
        try:
            if ctx.cancel_event.is_set():
                return RunResult("skipped", "trigger_refresh_cancelled")
            config = self.config_provider()
            if runtime_path(config).resolve() != self.execution.store.path.resolve():
                raise ValueError("trigger runtime database path changed")
            session = load_report_snapshot(config)
            dependencies = set(payload["dependencies"])
            if recovering and not self._current_recovery(payload):
                return RunResult("skipped", "trigger_recovery_superseded")
            if fresh and (
                not dependencies or dependencies != self._active_slow_dependencies()
            ):
                return RunResult("skipped", "trigger_dependencies_changed")
            if self._facts_key(dependencies, config, session) != payload["key"]:
                return RunResult("skipped", "trigger_snapshot_changed")
            snapshot = self.fact_loader(
                dependencies,
                config,
                as_of=self.clock(),
                session=session,
                clock=self.clock,
                # The full pool shares official throttles with report workers.
                # Allow one slow refresh interval, inside the job timeout.
                budget_seconds=self.SLOW_SECONDS if DISCLOSURES in dependencies else 120,
                cancelled=ctx.cancel_event.is_set,
                **({"source_recheck": True} if fresh else {}),
            )
            if ctx.cancel_event.is_set():
                return RunResult("skipped", "trigger_refresh_cancelled")
            if fresh:
                current = self.config_provider()
                if runtime_path(current).resolve() != self.execution.store.path.resolve():
                    return RunResult("skipped", "database_changed")
                if dependencies != self._active_slow_dependencies() or (
                    self._facts_key(dependencies, current, load_report_snapshot(current))
                    != payload["key"]
                ):
                    return RunResult("skipped", "trigger_snapshot_changed")
            if recovering:
                if not self._current_recovery(payload):
                    return RunResult("skipped", "trigger_recovery_superseded")
                with self._lock:
                    self._slow_key, self._slow_at = payload["key"], self.clock()
            if not recheck:
                with self._lock:
                    if self._slow_key != payload["key"]:
                        return RunResult("skipped", "trigger_dependencies_changed")
                    self._slow_snapshot = snapshot
                    self._slow_loaded_key = payload["key"]
            checks = source_checks(dependencies, snapshot)
            if recovering:
                # Reuse occurrence admission and report routing. Do not retry a
                # delivery, run a price condition or invent a missed past date.
                actions = self.evaluator.evaluate(
                    snapshot, now=self.clock(), event_paths=set(checks),
                    check_prices=False,
                )
                admitted = len(actions)
                if actions:
                    self._submit_pending(current)
            degraded = any(c["status"] != "available" for c in checks.values())
            return RunResult(
                "partial" if degraded else "succeeded",
                "trigger_sources_incomplete" if degraded else "trigger_sources_refreshed",
                artifacts={
                    "source_checks": checks,
                    **({"source_recovery": payload["source_recovery"],
                        "actions_admitted": admitted} if recovering else {}),
                    **(
                        {
                            "announcement_coverage": {
                                key.split(".")[1]: fact.status
                                for key, fact in snapshot.facts.items()
                                if key.startswith("announcements.")
                                and key.endswith(".coverage")
                            }
                        }
                        if DISCLOSURES in dependencies else {}
                    ),
                },
            )
        finally:
            if not recheck:
                self.kick()

    def _due(self, payload, ctx):
        """A clock lane remains available while free data sources are slow."""
        del payload
        try:
            if ctx.cancel_event.is_set():
                return RunResult("skipped", "trigger_due_cancelled")
            config = self.config_provider()
            if runtime_path(config).resolve() != self.execution.store.path.resolve():
                raise ValueError("trigger runtime database path changed")
            now = self.clock()
            snapshot = FactSnapshot(as_of=now, observed_at=now)
            snapshot.wildcard_symbols = tuple(monitored_symbols(config))
            if self._snapshot is not None:
                monitored = set(monitored_symbols(config))
                snapshot.events = [
                    event
                    for event in self._snapshot.events
                    if (
                        event.get("symbol") if isinstance(event, dict) else event.symbol
                    )
                    in monitored
                ]
            self.evaluator.evaluate(snapshot, now=now, check_prices=False)
            self._submit_pending(config)
            self.reconcile()
            return RunResult("succeeded", "trigger_due_complete")
        finally:
            self._arm()

    def _evaluate(self, payload, ctx):
        try:
            if ctx.cancel_event.is_set():
                return RunResult("skipped", "trigger_evaluation_cancelled")
            config = self.config_provider()
            if runtime_path(config).resolve() != self.execution.store.path.resolve():
                raise ValueError("trigger runtime database path changed")
            self.config = copy.deepcopy(config)
            slot = payload.get("collection_slot")
            if slot:
                from ..personal_monitor.tasks import market_deadlines

                eligible, _ = market_deadlines(config, self.clock())
                if (
                    (config.get("scheduler") or {}).get("data_collection_mode") != "three_daily"
                    or eligible is None or eligible.isoformat() != slot
                ):
                    return RunResult("skipped", "collection_slot_no_longer_due")
            # Manual dates must not wait behind slow market/disclosure sources.
            clock_snapshot = FactSnapshot(as_of=self.clock(), observed_at=self.clock())
            clock_snapshot.wildcard_symbols = tuple(monitored_symbols(config))
            self.evaluator.evaluate(clock_snapshot, now=self.clock(), check_prices=False)
            self._submit_pending(config)
            dependencies = set().union(
                *(
                    collect_dependencies(item["spec"])
                    for item in self.store.active()
                    if "series" not in item.get("valuation_binding", {})
                )
            )
            if dependencies:
                snapshot = self._load_facts(
                    config,
                    dependencies,
                    cancelled=ctx.cancel_event.is_set,
                    refresh=not payload.get("cached_only", False),
                )
                if not payload.get("cached_only") and any(
                    path.startswith("options.") for path in dependencies
                ):
                    from .option_watch import collect

                    snapshot.options = collect(
                        self.store.active(), self.option_runner, self.clock,
                        ctx.cancel_event.is_set, slot, self.POLL_SECONDS,
                    )
                if ctx.cancel_event.is_set():
                    return RunResult("skipped", "trigger_evaluation_cancelled")
                self.evaluator.evaluate(
                    snapshot, now=self.clock(), collection_slot=slot,
                    check_prices=not payload.get("cached_only", False), oil_only=False,
                )
                self._snapshot = snapshot
                self._submit_pending(config)
            self.reconcile()
            self.last_evaluated_at = self.clock().isoformat()
            self.last_error = ""
            return RunResult("succeeded", "trigger_evaluation_complete")
        except Exception as exc:  # noqa: BLE001 - preserve pending actions on admission failure
            self.last_error = type(exc).__name__
            logger.warning("Trigger evaluation unavailable: %s", self.last_error)
            return RunResult("failed", "trigger_evaluation:" + self.last_error)
        finally:
            self._arm()

    def _binding(self, action, label, grouped=None):
        context = action.get("context", {})
        details = []
        details.extend(
            f"采样报价 {path}={sample['value']}；源时间 {sample['source_time']}；"
            f"采集时间 {sample['collected_at']}（延迟报价，非实时）"
            for path, sample in context.get("quote_samples", {}).items()
        )
        if context.get("kind") == "dividend.next_payment":
            details.append("公开派息日 " + str(context.get("payment_date", "")))
            details.append(
                "、".join(
                    str(row.get("code", "")) for row in context.get("dividends", [])
                )
            )
            if context.get("freshness") == "unconfirmed":
                details.append("日期尚未重新核实，沿用最后已知公开计划")
            details.extend(
                f"{row.get('code')} 来源 {row.get('source')} 观测 {row.get('observed_at')}"
                for row in context.get("dividends", [])
            )
            details.append("非券商账户实际到账确认")
        if context.get("kind") == LIFECYCLE_KIND:
            details.append(context["title"])
            details.extend(event_text(row) for row in context.get("events", []))
        if context.get("symbol"):
            details.append(str(context["symbol"]))
        if context.get("report_period"):
            details.append(str(context["report_period"]))
        if "day_offset" in context:
            details.append(
                "公告当天"
                if context["day_offset"] == 0
                else f"公告后第{context['day_offset']}天"
            )
        result = {
            "action_id": action["id"],
            "owner": action["owner"],
            "number": action["number"],
            "revision": action["revision"],
            "kind": action["kind"],
            "chat_id": action["payload"].get("chat_id"),
            "config_path": str(Path(self.config_path).resolve()),
            "reason": f"触发器 #{action['number']}：{label}"
            + (" · " + " · ".join(details) if details else ""),
        }
        # Keep the actual disclosure evidence with the durable report request;
        # tomorrow's report must not rely on another provider finding it again.
        result["events"] = [
            copy.deepcopy(item.get("context", {}))
            for item in (grouped or [action])
            if item.get("context", {}).get("event_id")
        ]
        if grouped and len(grouped) > 1:
            result["action_ids"] = sorted(item["id"] for item in grouped)
        if context.get("valuation_hit"):
            result["sample_batch"] = context["sample_batch"]
            result["audience_hash"] = context["audience_hash"]
            result["valuation_hits"] = [
                member["context"]["valuation_hit"] for member in (grouped or [action])
            ]
            result["reason"] = f"触发报告 · {len(result['valuation_hits'])} 条估值规则"
        elif context.get("collection_slot"):
            slot = context["collection_slot"]
            reasons = []
            for member in grouped or [action]:
                evidence = member["context"]
                samples = "、".join(
                    f"{path}={sample['value']}（源时间 {sample['source_time']}，"
                    f"采集时间 {sample['collected_at']}）"
                    for path, sample in evidence.get("quote_samples", {}).items()
                )
                reasons.append(
                    f"#{member['number']} {condition_summary(evidence['condition'])} {samples}"
                )
            result["collection_slot"] = slot
            result["reason"] = f"到价检查 {slot} · " + "；".join(reasons)
        elif grouped and len(grouped) > 1:
            symbols = sorted(
                {
                    item.get("context", {}).get("symbol")
                    for item in grouped
                    if item.get("context", {}).get("symbol")
                }
            )
            result["reason"] = (
                f"触发器 #{action['number']}：{label} · 本轮合并 {len(grouped)} 项公告事件 · "
                + "、".join(symbols)
            )
        return result

    def _submit_pending(self, config):
        # Register outside the shared transaction: registration owns its writes.
        register_report_jobs(self.execution, config=config)
        reports_enabled = bool(self.execution.module_status("reports")["enabled"])
        with self.store.transaction() as db:
            if db.execute(
                "SELECT 1 FROM trigger_actions a JOIN trigger_occurrences o "
                "USING(owner,number,occurrence_key) WHERE a.state='pending' AND "
                "json_extract(o.context,'$.valuation_hit.result_state')='waiting' LIMIT 1"
            ).fetchone():
                from ..valuation.oil_events import advance_oil_events

                advance_oil_events(db, self.execution, self.clock())
            if not reports_enabled:
                return
            # Read the entire pending set in this transaction. A claim page
            # boundary must not turn one collection into two deliveries.
            actions = []
            while page := self.store.claim_pending(
                limit=100, kinds=set(REPORT_JOB_IDS), db=db, now=self.clock()
            ):
                actions.extend(page)
                if len(page) < 100:
                    break
            groups = {}
            for action in actions:
                context = action.get("context", {})
                if context.get("valuation_hit"):
                    chat = action["payload"].get("chat_id")
                    if audience(config, chat)[1] != context["audience_hash"]:
                        self.store.mark_failed(
                            action["id"], "valuation_audience_changed", db=db
                        )
                        continue
                    key = (
                        "valuation", action["owner"], chat, action["kind"],
                        context["audience_hash"], context["sample_batch"],
                    )
                    groups.setdefault(key, []).append(action)
                    continue
                if context.get("collection_slot"):
                    key = (
                        "slot", action["owner"], action["payload"].get("chat_id"),
                        action["kind"], context["collection_slot"],
                    )
                    groups.setdefault(key, []).append(action)
                    continue
                key = (
                    (
                        action["owner"],
                        action["number"],
                        action["revision"],
                        action["action_index"],
                        action["kind"],
                        action["payload"].get("chat_id"),
                        context.get("date"),
                    )
                    if action["kind"] in {"brief", "daily"} and context.get("event_id")
                    else (action["id"],)
                )
                groups.setdefault(key, []).append(action)
            for grouped in groups.values():
                action = grouped[0]
                trigger = self.store.get(action["owner"], action["number"], db=db)
                binding = self._binding(action, trigger["label"], grouped)
                if not isinstance(binding["chat_id"], str) or not binding["chat_id"]:
                    for member in grouped:
                        self.store.mark_failed(
                            member["id"], "authenticated_chat_missing", db=db
                        )
                    continue
                job = REPORT_JOB_IDS[action["kind"]]
                routed = copy.deepcopy(config)
                routed["_trigger_context"] = binding
                # The existing report pipeline owns the full configured pool.
                payload = build_report_payload(
                    routed,
                    self.execution,
                    kind=action["kind"],
                    force=True,
                    report_id=action["payload"].get("report_id", "morning_snapshot"),
                    config_path=self.config_path,
                )
                identity = (
                    hashlib.sha256(
                        "|".join(sorted(item["id"] for item in grouped)).encode()
                    ).hexdigest()
                    if len(grouped) > 1
                    else action["id"]
                )
                run_id = self.execution.store.submit(
                    job,
                    payload,
                    request_id="trigger:" + identity,
                    source="trigger",
                    db=db,
                )
                for member in grouped:
                    self.store.mark_submitted(
                        member["id"], run_id, db=db, now=self.clock()
                    )
        self.execution.wake()

    def reconcile(self):
        """Settle from durable run receipts, including recovery after a restart."""
        for action in self.store.list_inflight_actions():
            run = (
                self.execution.store.get(action["run_id"])
                if action.get("run_id")
                else None
            )
            if run is None:
                self.store.mark_uncertain(action["id"], "execution_receipt_missing")
            elif run["status"] in TERMINAL:
                result = run.get("result") or {}
                self.store.mark_completed(
                    action["id"],
                    status=run["status"],
                    reason=result.get("reason") or run.get("reason", ""),
                    deliveries=result.get("deliveries"),
                    now=self.clock(),
                )
            elif (
                not self.store.action_allowed(action["id"])
                and run["status"] == "queued"
            ):
                self.execution.cancel(run["id"])
        self.store.finish_exhausted(now=self.clock())

    def health(self):
        counts = evaluation_counts(self.store.path)
        result = {
            "started": self.started,
            "active_count": sum(counts.values()),
            "signal_checks": counts,
            "last_evaluated_at": self.last_evaluated_at,
            "error": self.last_error or None,
        }
        config = self.config_provider()
        if self.started and result["active_count"]:
            if self._payment_session is None:
                from .snapshots import load_report_snapshot

                self._payment_session = {
                    "dividend_schedule": load_report_snapshot(config).get("dividend_schedule")
                }
            result["missing_disclosure_reports"] = missing_disclosures(
                self.store, self.clock(), self._slow_snapshot,
                timedelta(seconds=self.SOURCE_TIMEOUT_SECONDS),
            )
            result["missing_payment_reports"] = len(
                missing_payments(
                    self.store, config, self.clock(), self._payment_session,
                    timedelta(seconds=self.SOURCE_TIMEOUT_SECONDS),
                )
            )
        if (config.get("scheduler") or {}).get(
            "data_collection_mode"
        ) == "three_daily":
            from ..personal_monitor.tasks import collection_status

            calendar = collection_status(config, self.clock())
            result.update(
                collection_mode=calendar["collection_mode"],
                collection_times=[slot["time"] for slot in calendar["slots"]],
                collection_slots=calendar["slots"],
                collection_timezone=calendar["timezone"],
                next_collection_at=calendar["next_collection_at"],
                next_collection_by_slot=calendar["next_by_slot"],
            )
        return result
