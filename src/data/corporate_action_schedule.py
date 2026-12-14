"""Corporate actions and settlement data for reference holdings."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

import numpy as np

from .in_kind_ledger import InKindSchedule, build_in_kind_schedule


@dataclass(frozen=True)
class CorporateActionSlice:
    """Cash and share adjustments for the selected calendar and securities.

    ``cash_dividends`` is cash received per share held at the start of the
    session.  ``share_multipliers`` is the post-action share count divided by
    the pre-action count (bonus shares and splits).
    """

    cash_dividends: np.ndarray
    share_multipliers: np.ndarray
    gross_cash_dividends: np.ndarray | None = None
    dividend_tax_costs: np.ndarray | None = None
    share_rounding_up: np.ndarray | None = None
    in_kind: InKindSchedule | None = None

    def __post_init__(self) -> None:
        cash = np.asarray(self.cash_dividends, dtype=np.float64)
        multipliers = np.asarray(self.share_multipliers, dtype=np.float64)
        gross = (
            cash.copy()
            if self.gross_cash_dividends is None
            else np.asarray(self.gross_cash_dividends, dtype=np.float64)
        )
        taxes = (
            np.zeros_like(cash)
            if self.dividend_tax_costs is None
            else np.asarray(self.dividend_tax_costs, dtype=np.float64)
        )
        rounding = (
            np.zeros_like(cash, dtype=np.bool_)
            if self.share_rounding_up is None
            else np.asarray(self.share_rounding_up, dtype=np.bool_)
        )
        if cash.ndim == 1:
            cash = cash.reshape(-1, 1)
        if multipliers.ndim == 1:
            multipliers = multipliers.reshape(-1, 1)
        if gross.ndim == 1:
            gross = gross.reshape(-1, 1)
        if taxes.ndim == 1:
            taxes = taxes.reshape(-1, 1)
        if rounding.ndim == 1:
            rounding = rounding.reshape(-1, 1)
        if rounding.shape != cash.shape:
            raise ValueError("share rounding and cash arrays must have the same shape")
        if cash.ndim != 2 or multipliers.ndim != 2:
            raise ValueError("corporate action arrays must be two-dimensional")
        if (
            cash.shape != multipliers.shape
            or cash.shape != gross.shape
            or cash.shape != taxes.shape
        ):
            raise ValueError("corporate action arrays must have the same shape")
        if np.any(~np.isfinite(cash)) or np.any(cash < 0.0):
            raise ValueError("cash dividends must be finite and non-negative")
        if np.any(~np.isfinite(gross)) or np.any(~np.isfinite(taxes)):
            raise ValueError("gross dividends and tax costs must be finite")
        if (
            np.any(gross < cash)
            or np.any(taxes < 0.0)
            or not np.allclose(gross - taxes, cash)
        ):
            raise ValueError("gross dividend, tax cost and net cash must reconcile")
        if np.any(~np.isfinite(multipliers)) or np.any(multipliers <= 0.0):
            raise ValueError("share multipliers must be finite and positive")
        object.__setattr__(self, "cash_dividends", cash)
        object.__setattr__(self, "share_multipliers", multipliers)
        object.__setattr__(self, "gross_cash_dividends", gross)
        object.__setattr__(self, "dividend_tax_costs", taxes)
        object.__setattr__(self, "share_rounding_up", rounding)
        if self.in_kind is None:
            object.__setattr__(self, "in_kind", InKindSchedule.empty(cash.shape[0]))
        elif self.in_kind.prices.shape[0] != cash.shape[0]:
            raise ValueError("in-kind schedule and cash arrays must have the same rows")

    @classmethod
    def empty(cls, rows: int, columns: int) -> CorporateActionSlice:
        shape = (max(0, int(rows)), max(0, int(columns)))
        return cls(
            cash_dividends=np.zeros(shape, dtype=np.float64),
            share_multipliers=np.ones(shape, dtype=np.float64),
            gross_cash_dividends=np.zeros(shape, dtype=np.float64),
            dividend_tax_costs=np.zeros(shape, dtype=np.float64),
        )

    def sliced(self, start: int, end: int) -> CorporateActionSlice:
        return CorporateActionSlice(
            cash_dividends=self.cash_dividends[start:end].copy(),
            share_multipliers=self.share_multipliers[start:end].copy(),
            gross_cash_dividends=self.gross_cash_dividends[start:end].copy(),
            dividend_tax_costs=self.dividend_tax_costs[start:end].copy(),
            share_rounding_up=self.share_rounding_up[start:end].copy(),
            in_kind=self.in_kind.sliced(start, end),
        )

    def scaled(self, factor: float) -> CorporateActionSlice:
        """Scale cash amounts with the execution currency, not share counts."""
        return CorporateActionSlice(
            cash_dividends=self.cash_dividends * float(factor),
            share_multipliers=self.share_multipliers.copy(),
            gross_cash_dividends=self.gross_cash_dividends * float(factor),
            dividend_tax_costs=self.dividend_tax_costs * float(factor),
            share_rounding_up=self.share_rounding_up.copy(),
            in_kind=self.in_kind.scaled(float(factor)),
        )

    def with_withholding(self, rate: float) -> CorporateActionSlice:
        """Apply one account-level withholding rate exactly once to gross cash."""
        value = float(rate)
        if not 0.0 <= value < 1.0:
            raise ValueError("withholding rate must be in [0, 1)")
        gross = self.gross_cash_dividends.copy()
        taxes = gross * value
        return CorporateActionSlice(
            cash_dividends=gross - taxes,
            share_multipliers=self.share_multipliers.copy(),
            gross_cash_dividends=gross,
            dividend_tax_costs=taxes,
            share_rounding_up=self.share_rounding_up.copy(),
            in_kind=self.in_kind,
        )


def build_corporate_action_schedule(
    actions: Iterable[object] | None,
    dates: Iterable[object],
    symbols: Iterable[str],
    *,
    require_published_at: bool = True,
    external_prices: dict | None = None,
) -> CorporateActionSlice:
    """Convert dated ``CorporateAction`` objects into a strict matrix.

    The ex-date is applied on the first available trading row on or after the
    ex-date.  Unsupported rights issues or incomplete share-changing actions
    fail closed instead of being silently ignored.
    """
    date_values = np.asarray(
        [np.datetime64(str(value)[:10], "D") for value in dates],
        dtype="datetime64[D]",
    )
    symbol_values = [str(value) for value in symbols]
    result = CorporateActionSlice.empty(len(date_values), len(symbol_values))
    cash = result.cash_dividends.copy()
    gross_cash = result.gross_cash_dividends.copy()
    multipliers = result.share_multipliers.copy()
    rounding = result.share_rounding_up.copy()
    if not actions:
        return result

    actions = list(actions)
    in_kind = build_in_kind_schedule(
        actions, date_values, symbol_values, external_prices
    )
    symbol_index = {symbol: index for index, symbol in enumerate(symbol_values)}
    for action in actions:
        code = str(getattr(action, "code", ""))
        if code not in symbol_index:
            raise ValueError(
                f"corporate action code is outside the market universe: {code}"
            )
        ex_date = getattr(action, "ex_date", None)
        if ex_date is None:
            raise ValueError(f"corporate action {code} has no ex-date")
        ex_day = np.datetime64(str(ex_date)[:10], "D")
        row = int(np.searchsorted(date_values, ex_day, side="left"))
        if row >= len(date_values):
            # Actions after the requested history do not affect this slice.
            continue
        if getattr(action, "action_type", "") == "in_kind_distribution":
            continue
        if getattr(action, "rights_price", None) is not None:
            raise ValueError(
                f"rights issue is not supported by the execution contract: {code} {ex_date}"
            )
        cash_value = getattr(action, "cash_per_share", None)
        multiplier_value = getattr(action, "share_multiplier", None)
        rounding_rule = getattr(action, "share_rounding", "none")
        if rounding_rule not in {"none", "ceil"}:
            raise ValueError(f"unsupported share rounding for {code} {ex_date}")
        if rounding_rule != "none" and multiplier_value is None:
            raise ValueError(f"share rounding requires a multiplier: {code} {ex_date}")
        raw_factor = getattr(action, "raw_adjustment_factor", None)
        if cash_value is None and multiplier_value is None:
            if raw_factor is not None and not np.isclose(float(raw_factor), 1.0):
                raise ValueError(
                    f"unresolved corporate action factor for {code} {ex_date}"
                )
            raise ValueError(
                f"corporate action has no cash or share effect: {code} {ex_date}"
            )
        if cash_value is not None:
            published_at = getattr(action, "published_at", None)
            if require_published_at and (
                published_at is None or published_at > ex_date
            ):
                raise ValueError(
                    f"cash dividend lacks causal publication date: {code} {ex_date}"
                )
            from .corporate_action_currency import validate_cash_currency

            validate_cash_currency(action)
            cash_value = float(cash_value)
            if not np.isfinite(cash_value) or cash_value < 0.0:
                raise ValueError(f"invalid cash dividend for {code} {ex_date}")
            cash[row, symbol_index[code]] += cash_value
            gross_cash[row, symbol_index[code]] += cash_value
        if multiplier_value is not None:
            multiplier_value = float(multiplier_value)
            if not np.isfinite(multiplier_value) or multiplier_value <= 0.0:
                raise ValueError(f"invalid share multiplier for {code} {ex_date}")
            column = symbol_index[code]
            if multiplier_value != 1.0:
                if (rounding[row, column] or rounding_rule == "ceil") and multipliers[
                    row, column
                ] != 1.0:
                    raise ValueError(
                        f"multiple rounded share actions: {code} {ex_date}"
                    )
                rounding[row, column] = rounding_rule == "ceil"
                multipliers[row, column] *= multiplier_value
    return CorporateActionSlice(
        cash,
        multipliers,
        gross_cash_dividends=gross_cash,
        share_rounding_up=rounding,
        in_kind=in_kind,
    )
