"""Append-only receipts. A latest lookup never moves the UTC publication clock."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from ..core.execution import ExecutionStore
from . import REUSE, Rejected, funds, reference
from .brief import snapshot_brief
from .contracts import read_package, read_receipt
from .identity import resolve
from .profiles import Profiles


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Snapshots:
    def __init__(self, store: ExecutionStore, root: Path):
        self.store, self.root = store, root
        self.profiles = Profiles(store)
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
                "AND json_extract(evidence,'$.profile_id') IS NULL "
                "ORDER BY published_at DESC,rowid DESC LIMIT 1",
                (scope, symbol),
            ).fetchone()
        return self._admitted(row, fingerprint, now)

    def by_id(
        self,
        scope: str,
        snapshot_id: str,
        fingerprint: str | None,
        now: datetime,
        *,
        report_inputs: dict | None = None,
        original_report: bool = False,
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
        view = self._admitted(
            row, fingerprint, now, report_inputs, original_report=original_report
        )
        if view and job:
            view["job_id"] = job["id"]
        return view

    def _inputs(self, row) -> tuple[dict, dict | None]:
        evidence = json.loads(row["evidence"])
        profile = None
        if "profile_id" in evidence:
            saved = self.profiles.load(
                row["scope"],
                evidence["profile_id"],
                prepared="occurrence_id" in evidence,
            )
            if (
                saved["profile_hash"] != evidence["profile_hash"]
                or saved["model_version"] != evidence.get("model_version")
            ):
                raise Rejected("profile_mismatch")
            profile = saved["requested"]
        receipt = read_receipt(
            0,
            row["receipt"].encode(),
            row["symbol"],
            profile_hash=evidence.get("profile_hash"),
        )
        return receipt, profile

    def _admitted(
        self,
        row,
        fingerprint: str | None,
        now: datetime,
        report_inputs: dict | None = None,
        *,
        original_report: bool = False,
    ) -> dict | None:
        # Dated reports verify the published package even if the engine has changed.
        if not row or (not original_report and row["fingerprint"] != fingerprint):
            return None
        if (
            not timedelta(0)
            <= now - datetime.fromisoformat(row["published_at"])
            < REUSE
        ):
            return None
        receipt, profile = self._inputs(row)
        if report_inputs is None:
            report_inputs = {}
        try:
            env, _, gaps = read_package(
                self.root / row["id"],
                receipt,
                # Recheck dated reports at publication. Mutable source caches
                # and today's cutoff still apply to live price and trigger use.
                datetime.fromisoformat(row["published_at"]) if original_report else now,
                row["digest"],
                cache=None if original_report else self.root / "cache",
                report_inputs=report_inputs,
                profile=profile,
            )
        except Rejected as exc:
            if str(exc) == "stale_source":
                return None
            raise
        return self._view(env, dict(row), gaps, True, report_inputs)

    def recover(self, scope: str, run: str) -> dict | None:
        """A worker may die between the immutable insert and runtime.finish."""
        with self.store.connection() as db:
            row = db.execute(
                "SELECT * FROM valuation_snapshots WHERE scope=? AND run=?",
                (scope, run),
            ).fetchone()
        if row is None:
            return None
        receipt, profile = self._inputs(row)
        inputs = {}
        env, _, gaps = read_package(
            self.root / row["id"],
            receipt,
            datetime.fromisoformat(row["published_at"]),
            row["digest"],
            profile=profile,
            report_inputs=inputs,
        )
        return self._view(env, dict(row), gaps, False, inputs)

    @staticmethod
    def _view(
        env: dict, row: dict, gaps: list, hit: bool, inputs: dict
    ) -> dict:
        fund = inputs.get("fund")
        common = {
            "schema": env["schema"],
            "identity": {**resolve(env["symbol"], env["product"]), "name": env["name"]},
            "snapshot_id": row["id"],
            "published_at": row["published_at"],
            "envelope_sha256": row["digest"],
            "model_fingerprint": row["fingerprint"],
            "producer_version": env["producer_version"],
            "currency": env["currency"],
            "quote_as_of": env["quote_as_of"],
            "cache_hit": hit,
            "gaps": gaps,
            "warnings": json.loads(row["receipt"])["warnings"],
            "research_kind": "complete",
        }
        if fund is not None:
            if fund["reference"]:
                common["research_kind"] = "reference"
            elif fund.get("conditional"):
                common.update(
                    research_kind="conditional",
                    conditions=["仅比较折现率，未核实全部现金流"],
                )
            common["warnings"].append(funds.UNSUPPORTED)
            return dict(
                common,
                product=env["product"],
                fund=fund,
                source_count=len(fund["quality"]["sources"]),
                trigger_supported=False,
            )
        if env["schema"] == reference.SCHEMA:
            common["research_kind"] = "reference"
            return dict(
                common,
                reference=True,
                value_kind="reference",
                source_count=len(env["quality"]["sources"]),
                valuation_basis=env["quality"]["selected_route"],
                model_version=None,
                generated_at=None,
                **{
                    k: env[k]
                    for k in (
                        "quality",
                        "unit",
                        "price",
                        "as_of",
                        "source",
                        "meaning",
                        "reference_policy",
                        "scenarios",
                    )
                },
            )
        stock = env["stock"]
        extra = {}
        if audit := env.get("profile_audit"):
            evidence = json.loads(row["evidence"])
            if evidence["effective_overrides"] != audit["effective_overrides"]:
                raise Rejected("profile_mismatch")
            extra = {
                "profile_id": evidence["profile_id"],
                "profile_hash": audit["profile_hash"],
                "effective_overrides": audit["effective_overrides"],
                "evidence_ref": row["id"] + "#/profile_audit",
            }
        conditions = []
        if env["price"] is None:
            conditions.append("缺合格收盘价，暂停现价比较与隐含回报率反解")
        basis = inputs["bundle"]["target"].get("share_basis") or {}
        if (basis.get("bridge") or {}).get("conditional_shares"):
            conditions.append(
                f"停转提示未披露最终股数，假设按 {basis['as_of']} 的 "
                f"{basis['selected_value']:,.0f} 股计算，后续稀释未核实"
            )
        if conditions:
            common.update(
                research_kind="conditional",
                conditions=conditions,
                trigger_supported=False,
            )
        if "base" not in stock["scenarios"] or "not_comparable" in gaps:
            common["research_kind"] = "insufficient"
        return {
            **common,
            **extra,
            "price": env["price"],
            "brief": snapshot_brief(inputs["bundle"], stock),
            "source_count": len(env["sources"]),
            "model_version": stock.get("model_version"),
            "generated_at": stock["generated_at"],
            "valuation_basis": stock["valuation_basis"],
            "value_kind": stock["value_kind"],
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
        *,
        profile_id: str | None = None,
        occurrence_id: str | None = None,
    ) -> dict:
        saved = (
            self.profiles.load(scope, profile_id, prepared=bool(occurrence_id))
            if profile_id is not None
            else {}
        )
        inputs = {}
        env, digest, gaps = read_package(
            self.root / snapshot_id,
            receipt,
            utcnow(),
            profile=saved.get("requested"),
            report_inputs=inputs,
        )
        if saved and env.get("stock", {}).get("model_version") != saved["model_version"]:
            raise Rejected("profile_mismatch")
        if fund := inputs.get("fund"):
            if occurrence_id:
                raise Rejected("fund_trigger_unsupported", message=funds.UNSUPPORTED)
            extra = {
                "product": env["product"],
                "schema": env["schema"],
                "quality": fund["quality"],
                "sources": fund["quality"]["sources"],
                "as_of": fund["as_of"],
            }
        elif env["schema"] == reference.SCHEMA:
            if occurrence_id:
                raise Rejected("profile_mismatch")
            extra = {
                "schema": env["schema"],
                "quality": env["quality"],
                "sources": env["quality"]["sources"],
                "as_of": env["as_of"],
            }
        else:
            extra = {
                "sources": env["sources"],
                "model_version": env["stock"].get("model_version"),
                "generated_at": env["stock"]["generated_at"],
            }
        if saved:
            extra.update(
                {
                    "profile_id": profile_id,
                    "profile_hash": saved["profile_hash"],
                    "model_id": saved["model_id"],
                    "effective_overrides": env["profile_audit"]["effective_overrides"],
                }
            )
        if occurrence_id:
            extra["occurrence_id"] = occurrence_id
            projections = inputs["bundle"]["driver_model"].get("projections", {})
            extra["realized_prices"] = {
                name: [
                    r.get("price")
                    for r in p.get("bridge", {}).get("operating_path", [])
                ]
                for name, p in projections.items()
                if name in env["stock"]["scenarios"]
            }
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
                    **extra,
                    "gaps": gaps,
                    "quote_as_of": env["quote_as_of"],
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
        view = self._view(env, row, gaps, False, inputs)
        if occurrence_id:
            view["realized_prices"] = extra["realized_prices"]
        return view


def select(view: dict, args: dict) -> dict:
    """Only filter published quote-currency values, preserving the original rate keys."""
    item = view.copy()
    if "fund" in view:
        return funds.select(view, args)
    if view.get("reference"):
        rows = view["scenarios"]
        names = args.get("scenarios", reference.LABELS)
        if "hurdles" in args and any(
            args["hurdles"] != [rows[name]["rate"]] for name in names
        ):
            exc = Rejected("reference_rate_mismatch", message=reference.CLARIFY)
            return dict(item, state=exc.state, error=exc.error)
        return dict(item, state="ready", scenarios={k: rows[k] for k in names})
    grid = item.pop("grid")
    gaps = item["gaps"] = list(item["gaps"])
    scenarios = item.pop("scenarios")
    brief = item.get("brief") or {}
    item["brief"] = {"logic": brief.get("logic")}
    item["scenarios"] = {}
    if "base" not in scenarios or "not_comparable" in gaps:
        if brief.get("reason"):
            item["refusal_detail"] = brief["reason"]
        return dict(item, state="unvalued", research_kind="insufficient")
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
        case = brief.get("cases", {}).get(name, {})
        item["scenarios"][name] = {
            "assumptions": dict(case.get("fields", [])),
            "business_case": case.get("note"),
            "implied_discount_rate": row.get("implied_discount_rate"),
            "label": row["label"],
            "warnings": row["warnings"],
            "cash_flow_basis": row["cash_flow_basis"],
            "terminal_mode": row["terminal_mode"],
            "hurdle_prices_quote": chosen,
        }
    if {"low", "base"} <= item["scenarios"].keys() and brief.get("contrast"):
        item["brief"]["contrast"] = brief["contrast"]
    if any(g.endswith(":hurdle_missing") for g in gaps):
        item["error"] = Rejected("hurdle_missing").error
    return dict(item, state="partial" if gaps else "ready")
