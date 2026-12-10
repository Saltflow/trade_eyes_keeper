"""Opt-in announcement job on the existing executor, with an explicit store.

Assembly is intentionally explicit: instantiate with the host executor and call
start(). No production path, background thread or report worker is created here.
Timers enqueue only; source work runs on a separate executor lane. Shutdown drains
an already running request, but prevents subsequent fetches/submissions.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import RLock

from zoneinfo import ZoneInfo

from ..core.execution import TERMINAL, JobSpec, ModuleSpec, RunResult
from .announcement_dependencies import WEEKDAY_SLOTS, WEEKEND_SLOTS
from .announcement_service import run_slot
from .announcement_store import AnnouncementStore
from .announcement_submit import make_submit_callback

logger = logging.getLogger(__name__)
SHANGHAI = ZoneInfo("Asia/Shanghai")
# Design §5: a round gets 360 seconds. Executor cancellation is cooperative;
# this is not a claim of cross-process HTTP throttling or forced interruption.
ROUND_TIMEOUT_SECONDS = 360
SUMMARY_TIME = "09:50"  # Design §7: summaries run on every natural day.
MODULE_ID = "announcements"
JOB_ID = "announcements.slot"
TIMER_KEY = "announcements:slot"


def _local(at: datetime) -> datetime:
    if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("announcement slot time must be aware")
    return at.astimezone(SHANGHAI)


def announcement_slot(at: datetime) -> datetime | None:
    """Match the scheduled minute, including the weekend summary-only minute."""
    local = _local(at)
    times = WEEKEND_SLOTS if local.weekday() >= 5 else WEEKDAY_SLOTS
    if local.strftime("%H:%M") in set(times) | {SUMMARY_TIME}:
        return local.replace(second=0, microsecond=0)
    return None


def next_announcement_slot(at: datetime) -> datetime:
    """Next strictly future boundary; no replay of missed collection slots."""
    local = _local(at)
    for delta in (0, 1):
        day = local + timedelta(days=delta)
        times = WEEKEND_SLOTS if day.weekday() >= 5 else WEEKDAY_SLOTS
        for time in sorted(set(times) | {SUMMARY_TIME}):
            hour, minute = map(int, time.split(":"))
            candidate = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate > local:
                return candidate
    raise AssertionError("each natural day has announcement boundaries")


class _GuardedFetcher:
    def __init__(self, fetcher, check):
        self.fetcher, self.check = fetcher, check

    def fetch_announcements_status(self, codes, start, end, *, observed_at):
        self.check()
        return self.fetcher.fetch_announcements_status(
            codes, start, end, observed_at=observed_at
        )


class AnnouncementRuntime:
    """One opt-in module per host; pause/stop never stops the host executor."""

    def __init__(
        self,
        config: Mapping,
        execution,
        *,
        store_path: str | Path,
        config_path: str | Path,
        clock: Callable[[], datetime] | None = None,
        fetcher_factory: Callable | None = None,
    ):
        if execution.is_registered(MODULE_ID):
            raise ValueError("announcement module already registered")
        # Validate explicit path with S3b (including rejection of :memory:/empty).
        self.store = AnnouncementStore(store_path)
        self.config = deepcopy(dict(config))
        self.execution = execution
        self.clock = clock or (lambda: datetime.now(SHANGHAI))
        self.fetcher_factory = fetcher_factory or self._make_fetcher
        self.submit = make_submit_callback(self.config, execution, config_path)
        self.started = False
        self.last_error = ""
        self.last_summary = None
        self.last_slot_at = None
        self.diagnostics = ()
        self._pending_run = None
        self._lock = RLock()
        self._scope = sha256(str(self.store.path).encode()).hexdigest()
        execution.register(
            ModuleSpec(
                id=MODULE_ID,
                jobs=(
                    JobSpec(
                        id=JOB_ID,
                        handler=self._run_job,
                        lane="announcement_sources",
                        concurrency_key=JOB_ID,
                        timeout_seconds=ROUND_TIMEOUT_SECONDS,
                        recovery="unknown",
                    ),
                ),
            )
        )
        # register() can notify lifecycle on a persisted generation change.
        # Bind only afterwards: construction must not arm before host admission.
        execution.bind_lifecycle(MODULE_ID, self._lifecycle)

    def _make_fetcher(self):
        from ..data.announcement_fetcher import AnnouncementFetcher

        return AnnouncementFetcher(deepcopy(self.config))

    def start(self) -> None:
        if self.execution.module_status(MODULE_ID)["enabled"]:
            self.execution.enable(MODULE_ID)

    def stop(self, *, preserve_enabled: bool = False) -> None:
        """Fence work; a host shutdown preserves the persisted operator setting."""
        if preserve_enabled:
            self._lifecycle(False)
        else:
            self.execution.disable(MODULE_ID)

    def health(self) -> dict:
        with self._lock:
            return {
                "enabled": bool(self.execution.module_status(MODULE_ID)["enabled"]),
                "started": self.started,
                "last_error": self.last_error or None,
                "last_slot_at": (
                    self.last_slot_at.isoformat() if self.last_slot_at else None
                ),
                "diagnostics": deepcopy(list(self.diagnostics)),
                "last_summary": (
                    {
                        "active_rules": len(self.last_summary.active_rules),
                        "fetch_call_count": self.last_summary.fetch_call_count,
                        "documents": len(self.last_summary.documents),
                        "matches": len(self.last_summary.matches),
                        "submitted_releases": len(
                            self.last_summary.submitted_release_ids
                        ),
                    }
                    if self.last_summary else None
                ),
            }

    def _lifecycle(self, enabled: bool) -> None:
        with self._lock:
            self.started = enabled
            self.execution.cancel_timer(TIMER_KEY)
            if enabled:
                now = _local(self.clock())
                # Starting inside a slot minute is allowed; older slots are not.
                when = now if announcement_slot(now) else next_announcement_slot(now)
                self.execution.add_timer(
                    TIMER_KEY, when, self._timer, module_id=MODULE_ID
                )

    def _timer(self) -> None:
        with self._lock:
            if not self.started:
                return
            try:
                now = _local(self.clock())
                slot = announcement_slot(now)
                previous = (
                    self.execution.store.get(self._pending_run)
                    if self._pending_run
                    else None
                )
                if previous and previous["status"] not in TERMINAL:
                    self.diagnostics = ({"code": "announcement_job_busy"},)
                elif slot is not None:
                    result = self.execution.submit(
                        JOB_ID,
                        {"slot_at": slot.isoformat()},
                        request_id=f"announcement-slot:{self._scope}:{slot.isoformat()}",
                        source="announcement_schedule",
                    )
                    self._pending_run = (
                        result if isinstance(result, str) else result["id"]
                    )
                else:
                    self.diagnostics = ({"code": "announcement_slot_missed"},)
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.exception("Announcement timer failed")
            finally:
                if self.started:
                    try:
                        self.execution.add_timer(
                            TIMER_KEY,
                            next_announcement_slot(self.clock()),
                            self._timer,
                            module_id=MODULE_ID,
                        )
                    except Exception as exc:
                        self.last_error = f"{type(exc).__name__}: {exc}"
                        logger.exception("Announcement timer could not rearm")

    def _run_job(self, payload: dict, context) -> RunResult:
        try:

            def check():
                if not self.started or context.cancel_event.is_set():
                    raise RuntimeError("announcement_job_stopped")

            if not self.started or context.cancel_event.is_set():
                return RunResult("skipped", "announcement_job_stopped")
            slot = _local(datetime.fromisoformat(payload["slot_at"]))
            now = _local(self.clock())
            if announcement_slot(slot) != slot:
                return RunResult("skipped", "not_announcement_slot")
            # Use the real observation clock, never a queued historical slot as
            # first_seen. Late jobs beyond the approved round budget are skipped.
            if not 0 <= (now - slot).total_seconds() <= ROUND_TIMEOUT_SECONDS:
                return RunResult("skipped", "announcement_slot_stale")

            def factory():
                check()
                return _GuardedFetcher(self.fetcher_factory(), check)

            def submit(payload, request_id):
                check()
                return self.submit(payload, request_id)

            summary = run_slot(
                self.store,
                self.config,
                slot,
                factory,
                submit,
                clock=self.clock,
                markets=("A",) if slot.weekday() >= 5 else None,
                # Weekend 09:50 closes only the accepted summary boundary.
                # Do not enter collection even if the planner would return empty.
                collect=not (
                    slot.weekday() >= 5 and slot.strftime("%H:%M") == SUMMARY_TIME
                ),
            )
            self.last_slot_at = slot
            self.last_summary = summary
            self.diagnostics = tuple(asdict(d) for d in summary.diagnostics)
            failures = [d for d in self.diagnostics if "failed" in d["code"]]
            self.last_error = str(failures) if failures else ""
            return RunResult(
                "failed" if failures else "succeeded",
                self.last_error,
                artifacts=summary.to_dict(),
            )
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.diagnostics = (
                {"code": "announcement_job_failed", "detail": self.last_error},
            )
            logger.exception("Announcement job failed")
            return RunResult("failed", self.last_error)
