"""Announcement releases -> existing report queue; no rendering or delivery.

The caller owns the executor. Request IDs and release evidence are never rebuilt
on retry. A changed report configuration can cause the executor's existing input
conflict check to reject a retry; it must never be worked around with a new ID.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from pathlib import Path

from ..core.report_execution import submit_report


def make_submit_callback(
    config: Mapping, runtime, config_path: str | Path
) -> Callable[[dict, str], str]:
    """Pin settings and adapt frozen S4a payloads to daily/brief submissions."""
    if runtime is None:
        raise ValueError("explicit report runtime is required")
    if not isinstance(config_path, (str, Path)) or not str(config_path).strip():
        raise ValueError("explicit config_path is required")
    settings = deepcopy(dict(config))
    if "_trigger_context" in settings:
        raise ValueError("legacy trigger context cannot authorize an announcement")
    path = Path(config_path).resolve()

    def submit(payload: dict, request_id: str) -> str:
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("announcement request_id is required")
        if payload.get("request_id") != request_id or not payload.get("release_id"):
            raise ValueError("frozen release/request evidence is required")
        if not payload.get("batch_ids"):
            raise ValueError("release batch evidence is required")
        action = payload.get("action")
        if not isinstance(action, Mapping) or action.get("kind") not in (
            "daily",
            "brief",
        ):
            raise ValueError("announcement report kind must be daily or brief")
        action_payload = action.get("payload", {})
        if not isinstance(action_payload, Mapping):
            raise TypeError("action payload must be a mapping")
        report_id = action_payload.get("report_id", "morning_snapshot")
        if not isinstance(report_id, str) or not report_id.strip():
            raise ValueError("report_id must be nonempty")
        routed = deepcopy(settings)
        # This is evidence only. Legacy _trigger_context requires legacy table
        # bindings and must not be forged for the independent announcement store.
        routed["_announcement_context"] = deepcopy(payload)
        result = submit_report(
            routed,
            kind=action["kind"],
            report_id=report_id,
            force=True,
            source="announcement_trigger",
            request_id=request_id,
            runtime=runtime,
            config_path=path,
        )
        run_id = result.get("id") if isinstance(result, Mapping) else result
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("report submission returned no run_id")
        return run_id

    return submit
