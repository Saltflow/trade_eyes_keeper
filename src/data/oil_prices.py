"""Yahoo NYM continuous futures. Never infer a contract month or use a bar as last."""

from __future__ import annotations

import math
from datetime import datetime, timezone

import requests

# Yahoo Finance SLN2310, NYMEX. Allow TEK's normal live-quote tolerance
# after the stated feed delay, never carry a close across the weekend.
NYM_DELAY_SECONDS = 30 * 60
PROVIDER = "Yahoo Finance chart"
UNIT = "USD/bbl"
ZONE = "America/New_York"
SERIES = {"brent": ("Brent", "BZ=F"), "wti": ("WTI", "CL=F")}
URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}?interval=1m&range=1d"


def series_spec(key: str, config: dict) -> dict:
    from ..triggers.facts import MAX_LIVE_QUOTE_AGE_SECONDS

    benchmark, symbol = SERIES[key]
    maximum = (config.get("oil_prices") or {}).get(
        "max_age_seconds", NYM_DELAY_SECONDS + MAX_LIVE_QUOTE_AGE_SECONDS
    )
    if type(maximum) is not int or maximum <= 0:
        raise ValueError("invalid oil_prices.max_age_seconds")
    return {
        "series_id": key,
        "benchmark": benchmark,
        "symbol": symbol,
        "provider": PROVIDER,
        "url": URL.format(symbol),
        "unit": UNIT,
        "calendar": "NYM / Yahoo currentTradingPeriod.regular",
        "zone": ZONE,
        "contract": "Yahoo 近月连续期货，随供应商换月，非指定月份",
        "delay_seconds": NYM_DELAY_SECONDS,
        "max_age_seconds": maximum,
    }


def fetch_chart(spec: dict, timeout: float) -> dict:
    response = requests.get(
        spec["url"],
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=timeout,
        allow_redirects=False,
    )
    response.raise_for_status()
    return response.json()


def _time(value: int) -> datetime:
    if type(value) is not int:
        raise ValueError("missing_timestamp")
    return datetime.fromtimestamp(value, timezone.utc)


def oil_fact(key: str, config: dict, chart: dict | None, observed: datetime):
    from ..triggers.facts import FactValue

    spec = series_spec(key, config)
    path = f"commodities.{key}.last"
    info = {"series": spec, "refresh": "failed", "stale": None, "validity": "unknown"}
    error, price, stamp = "source_unavailable", None, None
    try:
        data = chart["chart"]
        if data["error"] is not None or len(data["result"]) != 1:
            raise ValueError
        meta = data["result"][0]["meta"]
        if (
            any(
                meta.get(k) != v
                for k, v in {
                    "symbol": spec["symbol"],
                    "exchangeName": "NYM",
                    "currency": "USD",
                    "exchangeTimezoneName": ZONE,
                    "instrumentType": "FUTURE",
                }.items()
            )
            or meta.get("isCMEFuture") is not True
        ):
            error = (
                "series_changed"
                if all(
                    meta.get(k)
                    for k in (
                        "symbol",
                        "exchangeName",
                        "currency",
                        "instrumentType",
                        "exchangeTimezoneName",
                    )
                )
                else "series_unknown"
            )
            raise ValueError
        # The feed identifies its rolling product by ticker and display name.
        # CL names include a month, while BZ names may not. Never pin that month.
        expected = "Brent Crude Oil" if key == "brent" else "Crude Oil"
        if (
            not str(meta.get("shortName", "")).startswith(expected)
            or meta.get("rollUnknown")
            or meta.get("rollStatus") in ("unknown", "ambiguous")
        ):
            error = "roll_unknown"
            raise ValueError
        error = "invalid_timestamp"
        stamp = _time(meta["regularMarketTime"])
        session = meta["currentTradingPeriod"]["regular"]
        start, end = _time(session["start"]), _time(session["end"])
        info["session"] = [start.isoformat(), end.isoformat()]
        if not start <= stamp <= end:
            error = "session_unknown"
            raise ValueError
        error = "missing_price"
        raw = meta["regularMarketPrice"]
        if type(raw) not in (float, int) or not math.isfinite(raw):
            raise ValueError
        price = raw
        age = (observed - stamp).total_seconds()
        stale = age > spec["max_age_seconds"]
        info.update(stale=stale, refresh="ok", age_seconds=age)
        error = "future" if age < 0 else "stale" if stale else ""
        if not error:
            info["validity"] = "valid"
    except (
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        ValueError,
        OverflowError,
        OSError,
    ):
        pass
    return FactValue(
        path=path,
        security=key,
        currency="USD",
        value=price,
        source=PROVIDER,
        as_of=stamp,
        observed_at=observed,
        status="unknown" if error else "available",
        error=error or None,
        oil=info,
    )
