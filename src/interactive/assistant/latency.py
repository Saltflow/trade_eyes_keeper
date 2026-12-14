"""Per-turn Feishu timings and a content-free, read-only operator view."""

from __future__ import annotations

import math
import sqlite3
import time
from contextlib import closing, contextmanager
from functools import wraps
from pathlib import Path


class TurnLatency:
    """One worker owns the clock. Only pre-worker boundaries use wall time."""

    def __init__(self):
        self.dequeued = time.time()
        self._start = time.monotonic()
        self.receive_ms = self.queue_ms = 0
        self._elapsed = {"model": 0.0, "tool": 0.0, "delivery": 0.0}
        self.calls = dict.fromkeys(self._elapsed, 0)

    def admission(self, received: float, admitted: float) -> None:
        self.receive_ms = max(0, round((admitted - received) * 1000))
        self.queue_ms = max(0, round((self.dequeued - admitted) * 1000))

    @contextmanager
    def measure(self, stage: str):
        # A mutation tool may itself send a preview. Charge nested delivery
        # time to delivery only, even when the tool or transport raises.
        start, before = time.monotonic(), sum(self._elapsed.values())
        self.calls[stage] += 1
        try:
            yield
        finally:
            nested = sum(self._elapsed.values()) - before
            self._elapsed[stage] += max(0.0, time.monotonic() - start - nested)

    def snapshot(self) -> dict:
        worker_ms = max(0, round((time.monotonic() - self._start) * 1000))
        return {
            "total_ms": self.receive_ms + self.queue_ms + worker_ms,
            "receive_ms": self.receive_ms,
            "queue_ms": self.queue_ms,
            **{key + "_ms": round(v * 1000) for key, v in self._elapsed.items()},
            **{key + "_calls": v for key, v in self.calls.items()},
        }


class TimedModel:
    """Keep the provider's deadline signature and count failed attempts too."""

    def __init__(self, client, latency: TurnLatency):
        self.client = client
        self.latency = latency

    @property
    def complete(self):
        original = self.client.complete

        @wraps(original)
        def measured(*args, **kwargs):
            with self.latency.measure("model"):
                return original(*args, **kwargs)

        return measured


def read_latency_summary(
    path: Path | str,
    *,
    window_hours: int = 24,
    limit: int = 5,
    now: float | None = None,
    chat: str | None = None,
    sender: str | None = None,
) -> dict:
    """Rank finished turns in one SQLite snapshot without fetching any bodies."""
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("limit must be an integer between 1 and 50")
    if type(window_hours) is not int or not 1 <= window_hours <= 24 * 365:
        raise ValueError("window_hours must be a positive integer up to one year")
    if (chat is not None or sender is not None) and not all(
        isinstance(v, str) and v.strip() for v in (chat, sender)
    ):
        raise ValueError("chat and sender must be supplied together")
    end = time.time() if now is None else float(now)
    if not math.isfinite(end):
        raise ValueError("invalid query timestamp")
    result = {
        "available": False,
        "window_hours": window_hours,
        "count": 0,
        "p50_ms": None,
        "p95_ms": None,
        "slowest": [],
    }
    try:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            # Nearest-rank percentiles in descending order. Limit only the
            # returned examples, never the population used for the quantiles.
            rows = db.execute(
                """
                WITH ranked AS (
                    SELECT l.turn_id, t.status, l.total_ms, l.receive_ms, l.queue_ms,
                           l.model_ms, l.tool_ms, l.delivery_ms, l.model_calls,
                           l.tool_calls, l.delivery_calls, COUNT(*) OVER () AS n,
                           ROW_NUMBER() OVER (ORDER BY total_ms DESC, turn_id) AS pos
                      FROM conversation_latency l
                      JOIN conversation_turns t ON t.id=l.turn_id
                     WHERE l.finished BETWEEN ? AND ?
                       AND (? IS NULL OR (t.chat=? AND t.sender=?))
                       AND length(l.turn_id)=32 AND l.turn_id NOT GLOB '*[^0-9a-f]*'
                       AND t.status IN ('completed','failed','delivery_failed',
                                        'interrupted','rejected')
                )
                SELECT * FROM ranked
                 WHERE pos<=? OR pos=n/2+1 OR pos=n/20+1 ORDER BY pos
                """,
                (end - 3600 * window_hours, end, chat, chat, sender, limit),
            ).fetchall()
    except (sqlite3.Error, OSError, RuntimeError):
        # Missing, pre-upgrade, busy and corrupt files are not empty samples.
        return result
    numeric = set(rows[0].keys()) - {"turn_id", "status"} if rows else set()
    if any(
        type(row[key]) is not int or row[key] < 0 for row in rows for key in numeric
    ):
        return result
    result["available"] = True
    for row in rows:
        item = dict(row)
        count, pos = item.pop("n"), item.pop("pos")
        result["count"] = count
        if pos == count // 2 + 1:
            result["p50_ms"] = item["total_ms"]
        if pos == count // 20 + 1:
            result["p95_ms"] = item["total_ms"]
        if pos <= limit:
            result["slowest"].append(item)
    return result
