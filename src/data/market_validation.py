"""Validate market history, source dates and explicit corporate actions."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pandas as pd

from .corporate_action_schedule import build_corporate_action_schedule
from .listing_dates import ListingDateEvidence
from .market_history import PriceHistoryBundle, corporate_action_issues


def validate_market_bundle(
    bundle: PriceHistoryBundle,
    code: str,
    start: date,
    end: date,
    *,
    require_current: bool = False,
    now: date | None = None,
    tolerance_days: int = 31,
) -> PriceHistoryBundle:
    """Validate coverage, aligned prices and executable corporate actions."""
    if not isinstance(bundle, PriceHistoryBundle):
        raise TypeError(f"{code}: not a point-in-time market bundle")
    bundle = bundle.validate()
    frame = bundle.prices
    dates = pd.to_datetime(frame["date"], errors="coerce").dropna()
    dates = dates.loc[dates.dt.date <= end]
    if dates.empty:
        raise ValueError(f"{code}: bundle has no valid dates through {end.isoformat()}")
    first = dates.min().date()
    last = dates.max().date()
    listing = None
    if bundle.listing_evidence is not None:
        listing = ListingDateEvidence.from_dict(bundle.listing_evidence).validate(code)
        if first < listing.listing_date:
            raise ValueError(
                f"{code}: prices precede official listing date "
                f"{listing.listing_date.isoformat()}"
            )
        if first != listing.listing_date:
            raise ValueError(
                f"{code}: first price {first.isoformat()} differs from official "
                f"listing date {listing.listing_date.isoformat()}"
            )
    if first > start + timedelta(days=tolerance_days) and (
        listing is None or listing.listing_date <= start
    ):
        raise ValueError(
            f"coverage starts at {first.isoformat()}, requested "
            f"{start.isoformat()}; official listing evidence required"
        )
    if last < end:
        raise ValueError(
            f"coverage ends at {last.isoformat()}, requested {end.isoformat()}"
        )
    if require_current:
        current = now or datetime.now(timezone.utc).date()
        if last < current - timedelta(days=14):
            raise ValueError(
                f"coverage ends at {last.isoformat()}, current data is stale"
            )
    for column in PriceHistoryBundle.REQUIRED_COLUMNS[1:]:
        if column not in frame:
            raise ValueError(f"missing required column {column}")
        if column == "tradable":
            continue
        if pd.to_numeric(frame[column], errors="coerce").isna().any():
            raise ValueError(f"column {column} contains missing values")
    issues = corporate_action_issues(bundle.actions)
    if issues:
        raise ValueError("; ".join(issues))
    build_corporate_action_schedule(
        bundle.actions,
        frame["date"],
        [str(code)],
        external_prices=bundle.external_prices,
    )
    # Cached bundles can contain newer or still-trading daily bars. Keep the
    # complete source contract checks above, then expose only the accepted
    # window to downstream consumers without rewriting cache.
    return replace(
        bundle,
        prices=frame.loc[pd.to_datetime(frame["date"]).dt.date <= end].copy(),
        actions=[action for action in bundle.actions if action.ex_date <= end],
        diagnostics=list(bundle.diagnostics),
    )
