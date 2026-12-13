"""Append-only receipts. A latest lookup never moves the UTC publication clock."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from ..core.execution import ExecutionStore
from . import REUSE, Rejected
from .contracts import read_package, read_receipt
from .identity import resolve


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Snapshots:
    def __init__(self, store: ExecutionStore, root: Path):
        self.store, self.root = store, root
        with store.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS valuation_snapshots(
                  id TEXT PRIMARY KEY, scope TEXT NOT NULL, symbol TEXT NOT NULL,
                  fingerprint TEXT NOT NULL, published_at TEXT NOT NULL,
                  digest TEXT NOT NULL, receipt TEXT NOT NULL, run TEXT UNIQUE NOT NULL,
                  evidence TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS valuation_latest ON valuation_snapshots(
                  scope,symbol,published_at DESC);
            """)

    def latest(
        self, scope: str, symbol: str, fingerprint: str, now: datetime
    ) -> dict | None:
        with self.store.connection() as db:
            row = db.execute(
                "SELECT * FROM valuation_snapshots WHERE scope=? AND symbol=? "
                "ORDER BY published_at DESC,rowid DESC LIMIT 1",
                (scope, symbol),
            ).fetchone()
        return self._admitted(row, fingerprint, now)

    def by_id(
        self,
        scope: str,
        snapshot_id: str,
        fingerprint: str,
        now: datetime,
        *,
        report_inputs: dict | None = None,
    ) -> dict | None:
        """Revalidate the exact authorized package, never substitute a newer one."""
        with self.store.connection() as db:
            row = db.execute(
                "SELECT * FROM valuation_snapshots WHERE scope=? AND id=?",
                (scope, snapshot_id),
            ).fetchone()
            # The original subscriber identifies the publishing job. A later
            # cache reader must not take its place in the rule's audit trail.
            job = None
            if (
                row
                and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='valuation_items'"
                ).fetchone()
            ):
                job = db.execute(
                    "SELECT j.id FROM valuation_items i JOIN valuation_jobs j "
                    "ON j.id=i.job WHERE i.run=? AND j.scope=? ORDER BY i.rowid LIMIT 1",
                    (row["run"], scope),
                ).fetchone()
        view = self._admitted(row, fingerprint, now, report_inputs)
        if view and job:
            view["job_id"] = job["id"]
        return view

    def _admitted(
        self, row, fingerprint: str, now: datetime, report_inputs: dict | None = None
    ) -> dict | None:
        if not row or row["fingerprint"] != fingerprint:
            return None
        if (
            not timedelta(0)
            <= now - datetime.fromisoformat(row["published_at"])
            < REUSE
        ):
            return None
        receipt = read_receipt(0, row["receipt"].encode(), row["symbol"])
        try:
            env, _, gaps = read_package(
                self.root / row["id"],
                receipt,
                now,
                row["digest"],
                cache=self.root / "cache",
                report_inputs=report_inputs,
            )
        except Rejected as exc:
            if str(exc) == "stale_source":
                return None
            raise
        return self._view(env, dict(row), gaps, True)

    def recover(self, scope: str, run: str) -> dict | None:
        """A worker may die between the immutable insert and runtime.finish."""
        with self.store.connection() as db:
            row = db.execute(
                "SELECT * FROM valuation_snapshots WHERE scope=? AND run=?",
                (scope, run),
            ).fetchone()
        if row is None:
            return None
        receipt = read_receipt(0, row["receipt"].encode(), row["symbol"])
        env, _, gaps = read_package(
            self.root / row["id"],
            receipt,
            datetime.fromisoformat(row["published_at"]),
            row["digest"],
        )
        return self._view(env, dict(row), gaps, False)

    @staticmethod
    def _view(env: dict, row: dict, gaps: list, hit: bool) -> dict:
        stock = env["stock"]
        return {
            "identity": {**resolve(env["symbol"]), "name": env["name"]},
            "snapshot_id": row["id"],
            "published_at": row["published_at"],
            "source_count": len(env["sources"]),
            "envelope_sha256": row["digest"],
            "model_fingerprint": row["fingerprint"],
            "model_version": stock.get("model_version"),
            "generated_at": stock["generated_at"],
            "valuation_basis": stock["valuation_basis"],
            "value_kind": stock["value_kind"],
            "producer_version": env["producer_version"],
            "currency": env["currency"],
            "quote_as_of": env["quote_as_of"],
            "cache_hit": hit,
            "gaps": gaps,
            "warnings": json.loads(row["receipt"])["warnings"],
            "grid": env["hurdles"]["grid"],
            "scenarios": stock["scenarios"],
        }

    def publish(
        self,
        scope: str,
        run: str,
        snapshot_id: str,
        fingerprint: str,
        receipt: dict,
        check,
    ) -> dict:
        env, digest, gaps = read_package(self.root / snapshot_id, receipt, utcnow())
        row = {
            "id": snapshot_id,
            "scope": scope,
            "symbol": env["symbol"],
            "run": run,
            "fingerprint": fingerprint,
            "digest": digest,
            "receipt": json.dumps(receipt),
            "evidence": json.dumps(
                {
                    "sources": env["sources"],
                    "gaps": gaps,
                    "model_version": env["stock"].get("model_version"),
                    "quote_as_of": env["quote_as_of"],
                    "generated_at": env["stock"]["generated_at"],
                }
            ),
        }
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            check()
            row["published_at"] = utcnow().isoformat(timespec="microseconds")
            db.execute(
                "INSERT INTO valuation_snapshots VALUES "
                "(:id,:scope,:symbol,:fingerprint,:published_at,:digest,:receipt,:run,:evidence)",
                row,
            )
        return self._view(env, row, gaps, False)


def select(view: dict, args: dict) -> dict:
    """Only filter published quote-currency values, preserving the original rate keys."""
    item = view.copy()
    grid = item.pop("grid")
    gaps = item["gaps"] = list(item["gaps"])
    scenarios = item.pop("scenarios")
    item["scenarios"] = {}
    if "base" not in scenarios or "not_comparable" in gaps:
        return dict(item, state="unvalued")
    for name in args.get("scenarios", ("low", "base", "high")):
        if name not in scenarios or name + ":not_comparable" in gaps:
            gaps.append(name + ":scenario_missing")
            continue
        row = scenarios[name]
        prices = {Decimal(k): (k, v) for k, v in row["hurdle_prices_quote"].items()}
        chosen = {}
        for rate in args.get("hurdles", grid):
            key, value = prices.get(Decimal(str(rate)), (str(rate), None))
            if value is None or value <= 0:
                gaps.append(f"{name}:{key}:hurdle_missing")
                value = None
            chosen[key] = value
        item["scenarios"][name] = {
            "label": row["label"],
            "warnings": row["warnings"],
            "cash_flow_basis": row["cash_flow_basis"],
            "terminal_mode": row["terminal_mode"],
            "hurdle_prices_quote": chosen,
        }
    if any(g.endswith(":hurdle_missing") for g in gaps):
        item["error"] = Rejected("hurdle_missing").error
    return dict(item, state="partial" if gaps else "ready")
