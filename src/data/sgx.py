"""SGX public website prices: delayed snapshots and unadjusted daily bars."""

from __future__ import annotations

import json
import math
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pandas as pd
from zoneinfo import ZoneInfo

from ..ah_quotes import SGX_PRICES
from ..data_hub.http import AuthorityHTTP
from ..data_hub.parsing import hash_lock
from ..data_hub.storage import atomic_write, fingerprint, load
from ..platform_composition import authority_for

BASE = "https://api.sgx.com/securities/v1.1"
ZONE = ZoneInfo("Asia/Singapore")
# SGX public quotes are delayed by two minutes. Share one response across
# symbols and processes for at most that interval, even between schedule slots.
# This is a cache lifetime, not permission to use a stale source timestamp.
SNAPSHOT_DELAY = timedelta(minutes=2)


REIT_OVERVIEW = "https://www.reit-tirement.com/"


def reit_quote_sessions(code: str, observed: datetime) -> tuple[str, ...]:
    """P/NAV is a dated publisher quote, not a completed OHLC bar."""
    from .market_calendar import resolve_market_data_cutoff, resolve_market_session

    closed = resolve_market_data_cutoff(code, date.max, as_of=observed)
    session = resolve_market_session(code, as_of=observed)
    dates = (closed.effective_end.isoformat(),)
    if session and session.open <= observed < session.close:
        # A morning publication also remains dated today over the lunch break.
        dates += (observed.astimezone(ZONE).date().isoformat(),)
    return dates


def reit_multiple(page: str, symbol: str, session: str, *active: str) -> dict:
    """Read the publisher's P/NAV, separately from corporate PE and PB."""
    payload = page.split("const sreits = ", 1)
    if len(payload) != 2:
        raise ValueError("missing SG REIT dataset")
    rows, _ = json.JSONDecoder().raw_decode(payload[1].lstrip())
    matches = [r for r in rows if r.get("stock_code") == symbol]
    if not matches:
        return {}
    (row,) = matches
    if (
        row.get("code") != symbol
        or row.get("currency") != "SGD"
        or row.get("price_date") not in (session, *active)
        or not all(
            type(row.get(k)) in (int, float) and math.isfinite(row[k]) and row[k] > 0
            for k in ("nav", "p_nav", "price")
        )
        or round(row["price"] / row["nav"], 2) != row["p_nav"]
    ):
        raise ValueError("SG REIT identity, currency, session or P/NAV mismatch")
    return {
        "price_to_nav": row["p_nav"],
        "nav_per_unit": row["nav"],
        "nav_quote": row["price"],
        "nav_quote_date": row["price_date"],
        "nav_source": REIT_OVERVIEW,
    }


class SGXSource:
    """Share one market snapshot per configured collection slot across processes.

    This is a website interface without a published API quota or stability SLA.
    AuthorityHTTP enforces persistent admission and stops on access denial.
    """

    def __init__(self, config: dict, *, http=None, timeout=30, cache_until=None):
        self.config, self.timeout = config, timeout
        self.authority = authority_for(Path(__file__).resolve().parents[2], config)
        self.http = http
        self.cache_until = cache_until
        self._memo = {}

    def _read(
        self, url: str, field: str, *, daily=False, required_close=None
    ) -> list[dict]:
        now = datetime.now(ZONE)
        until = self.cache_until(now) if self.cache_until else now
        if daily:
            until = datetime.combine(now.date() + timedelta(days=1), time(), ZONE)
        if not self.cache_until and not daily and url in self._memo:
            fetched, rows = self._memo[url]
            if timedelta(0) <= now - fetched < SNAPSHOT_DELAY:
                return rows
        path = self.authority.materials_root / "sgx" / f"{fingerprint(url)}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        with hash_lock(path.with_suffix(".lock"), timeout=self.timeout):
            cached = load(path) if path.exists() else {}
            if (
                cached
                and (self.cache_until or daily)
                and now < datetime.fromisoformat(cached["valid_until"])
                and (
                    not daily
                    or cached.get("error")
                    or not required_close
                    or (
                        cached.get("fetched_at")
                        and datetime.fromisoformat(cached["fetched_at"])
                        >= required_close
                    )
                )
            ):
                if cached.get("error"):
                    raise ValueError(cached["error"])
                # Check fetched_at as well, including legacy entries that
                # would otherwise survive until the next scheduled collection.
                if daily:
                    if cached.get("fetched_at"):
                        self._memo[url] = (
                            datetime.fromisoformat(cached["fetched_at"]),
                            cached["data"],
                        )
                    return cached["data"]
                fetched = cached.get("fetched_at")
                if (
                    fetched
                    and timedelta(0)
                    <= now - datetime.fromisoformat(fetched)
                    < SNAPSHOT_DELAY
                ):
                    return cached["data"]
            record = {"url": url, "valid_until": until.isoformat()}
            client = (
                self.http
                if isinstance(self.http, AuthorityHTTP)
                else AuthorityHTTP(self.authority, self.http)
            )
            try:
                response = client.get(url, timeout=self.timeout)
                response.raise_for_status()
                payload = response.json()
                if str(payload.get("meta", {}).get("code")) != "200":
                    raise ValueError(f"sgx_api_error: {payload.get('meta')}")
                rows = payload.get("data", {}).get(field)
                if not isinstance(rows, list) or not rows:
                    raise ValueError("sgx_empty_or_invalid_response")
                if not daily:
                    record["valid_until"] = min(until, now + SNAPSHOT_DELAY).isoformat()
                record.update(data=rows, fetched_at=now.isoformat())
                atomic_write(path, record)
                self._memo[url] = (now, rows)
                return rows
            except Exception as exc:
                # No tight retries, including across a service restart.
                atomic_write(path, {**record, "error": str(exc)})
                raise
            finally:
                if client is not self.http:
                    client.close()

    def _security(self, code: str, *, allow_missing=False) -> dict | None:
        normalized = str(code).upper().replace("-SI", ".SI")
        if not normalized.endswith(".SI"):
            raise ValueError("SGX symbols require the .SI suffix")
        symbol = normalized[:-3]
        rows = self._read(
            SGX_PRICES,
            "prices",
        )
        matches = [row for row in rows if row.get("nc") == symbol]
        if not matches and allow_missing:
            return None
        if len(matches) != 1:
            raise ValueError(f"sgx_security_not_unique_or_missing: {symbol}")
        return matches[0]

    @staticmethod
    def _row(raw: dict) -> dict:
        # The official website parses trading_time as UTC, not Singapore time.
        stamp = (
            datetime.strptime(raw["trading_time"], "%Y%m%d_%H%M%S")
            .replace(tzinfo=timezone.utc)
            .astimezone(ZONE)
        )
        result = {"date": stamp.date().isoformat(), "quote_time": stamp.isoformat()}
        for target, source in (
            ("open", "o"),
            ("close", "lt"),
            ("high", "h"),
            ("low", "l"),
            ("prev_close", "pv"),
            ("volume", "vl"),
            ("amount", "v"),
            ("change", "c"),
            ("change_pct", "p"),
        ):
            value = raw.get(source)
            result[target] = (
                float(value)
                if isinstance(value, (int, float)) and math.isfinite(value)
                else None
            )
        prices = [result[k] for k in ("open", "close", "high", "low")]
        if any(v is None or v <= 0 for v in prices) or not (
            result["low"]
            <= min(result["open"], result["close"])
            <= max(result["open"], result["close"])
            <= result["high"]
        ):
            raise ValueError("sgx_invalid_ohlc")
        if result["volume"] is not None:
            if result["volume"] < 0:
                raise ValueError("sgx_invalid_volume")
            result["volume"] *= 1000  # Official label: Volume (000s).
        result.update(
            stock_code=f"{raw['nc']}.SI",
            name=raw.get("n"),
            currency=raw.get("cur"),
            source="sgx_public_delayed",
            delay_seconds=int(SNAPSHOT_DELAY.total_seconds()),
            timestamp_kind="delayed_market_snapshot",
        )
        return result

    def quote(self, code: str) -> dict:
        current = self._security(code)
        return self._quote_row(code, current)

    def _quote_row(self, code: str, current: dict, history=None) -> dict:
        # SGX resets OHLC before the opening auction. Only a matching official
        # bar may supply yesterday's close. Never timestamp it as today's trade.
        if not all(
            type(current.get(k)) in (float, int) and current[k] == 0
            for k in ("o", "h", "l", "vl")
        ):
            return self._row(current)
        from .market_calendar import resolve_market_data_cutoff, resolve_market_session

        now = datetime.now(ZONE)
        session = resolve_market_session(code, as_of=now)
        stamp = (
            datetime.strptime(current["trading_time"], "%Y%m%d_%H%M%S")
            .replace(tzinfo=timezone.utc)
            .astimezone(ZONE)
        )
        if (
            not session
            or now >= session.open
            or stamp.date() != now.date()
            or stamp > now
            or current.get("lt") != current.get("pv")
        ):
            raise ValueError("sgx_invalid_ohlc")
        cutoff = resolve_market_data_cutoff(code, now.date(), as_of=now)
        expected = cutoff.session_close.astimezone(timezone.utc).strftime(
            "%Y%m%d_%H%M%S"
        )
        rows = self._history_rows(current) if history is None else history
        matches = [r for r in rows if r.get("trading_time") == expected]
        if len(matches) != 1 or matches[0].get("lt") != current["pv"]:
            raise ValueError("sgx_preopen_close_conflict")
        bar = self._row(matches[0])
        if bar["currency"] and bar["currency"] != current.get("cur"):
            raise ValueError("sgx_preopen_currency_conflict")
        bar.update(
            name=current.get("n"),
            currency=current.get("cur"),
            source="sgx_historic_close",
            timestamp_kind="closed_session",
        )
        return bar

    def security_identity(self, code: str) -> dict | None:
        """Resolve the official directory identity, including suspended shares."""
        row = self._security(code, allow_missing=True)
        if row is None:
            return None
        return {
            "code": row["nc"] + ".SI",
            "name": row["n"],
            "market": "sg",
            "exchange": "SGX",
            "currency": row["cur"],
            "source": "sgx_public_directory",
        }

    def _history_rows(self, current: dict, *, required_close=None) -> list[dict]:
        category = current["type"]
        if not str(category).isalnum():
            raise ValueError("sgx_invalid_security_category")
        rows = self._read(
            f"{BASE}/charts/historic/{category}/code/{current['nc']}/1y",
            "historic",
            daily=True,
            required_close=required_close,
        )
        if any(row.get("nc") != current["nc"] for row in rows):
            raise ValueError("sgx_history_security_mismatch")
        return rows

    def valuation_close(self, code: str) -> dict:
        """Prefer daily history, then an exact SGX closing snapshot on publication lag."""
        from ..ah_quotes import sgx_receipt
        from .market_calendar import resolve_market_data_cutoff

        end = resolve_market_data_cutoff(code, date.max).session_close.astimezone(ZONE)
        current = self._security(code)
        data = self._history_rows(current, required_close=end)
        url = f"{BASE}/charts/historic/{current['type']}/code/{current['nc']}/1y"
        fetched, _ = self._memo[url]
        stamp = end.astimezone(timezone.utc).strftime("%Y%m%d_%H%M%S")
        matches = [r for r in data if r["trading_time"] == stamp]
        # The same SGX prices feed used by history() publishes the closing
        # snapshot before the chart. Never replace a conflicting or duplicate bar.
        if not matches and current["trading_time"] == stamp:
            prior = resolve_market_data_cutoff(code, end.date() - timedelta(days=1))
            previous = prior.session_close.astimezone(timezone.utc).strftime(
                "%Y%m%d_%H%M%S"
            )
            if max(r["trading_time"] for r in data) != previous:
                raise ValueError("sgx_missing_previous_session")
            (last,) = [r for r in data if r["trading_time"] == previous]
            row = self._row(current)
            row.update(
                previous_history_close=self._row(last)["close"],
                previous_history_day=prior.effective_end.isoformat(),
            )
            retrieved, _ = self._memo[SGX_PRICES]
            return sgx_receipt(code, row, end.isoformat(), retrieved.isoformat())
        (raw,) = matches
        row = self._row(raw)
        if current["cur"] != "SGD" or row["name"] not in (None, current["n"]):
            raise ValueError("SGX directory mismatch")
        row.update(
            name=current["n"], currency=current["cur"], timestamp_kind="daily_close"
        )
        result = sgx_receipt(code, row, end.isoformat(), fetched.isoformat())
        if result["url"] != url or raw.get("cur") not in (None, "SGD"):
            raise ValueError("SGX history mismatch")
        return result

    def history(self, code: str, days: int = 120) -> pd.DataFrame:
        current = self._security(code)
        rows = self._history_rows(current)
        # The SGX one-year chart can start with zero-only placeholders
        # before the first priced bar. Never fill them, discard interior
        # gaps, or weaken the current quote's OHLC validation.
        ordered = sorted(rows, key=lambda r: r["trading_time"])
        bars = []
        omitted = []
        for raw in ordered:
            if not bars and all(
                type(raw.get(k)) in (int, float) and raw[k] == 0
                for k in ("o", "h", "l", "lt", "pv", "vl", "v")
            ):
                stamp = datetime.strptime(raw["trading_time"], "%Y%m%d_%H%M%S").replace(
                    tzinfo=timezone.utc
                )
                omitted.append(stamp.astimezone(ZONE).date().isoformat())
                continue
            bars.append(self._row(raw))
        if not bars:
            raise ValueError("sgx_no_priced_history")
        # Historic feed can lag today's snapshot; both supply real OHLC values.
        latest = self._quote_row(code, current, rows)
        frame = pd.DataFrame([*bars, latest])
        frame["date"] = pd.to_datetime(frame["date"])
        start = pd.Timestamp(datetime.now(ZONE).date() - timedelta(days=days))
        frame = frame.sort_values("date", kind="stable").drop_duplicates(
            "date", keep="last"
        )
        frame = frame.loc[frame["date"] >= start].reset_index(drop=True)
        frame.attrs.update(
            source=latest["source"],
            adjustment="unadjusted",
            omitted_leading_zero_dates=omitted,
        )
        return frame
