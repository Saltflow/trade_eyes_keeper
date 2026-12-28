"""One source-timed quote snapshot for reports, valuation and delivery receipts.

Before opening, a verified raw closing bar can confirm the reference price.
Never replace a missing live price or label a fetch time as a source time.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone

from zoneinfo import ZoneInfo

from ..data.market_calendar import resolve_market_data_cutoff, resolve_market_session
from ..instruments.classifier import detect_market
from ..models.schemas import StockPriceData

STATUSES = ("realtime", "delayed", "last_close", "unavailable")
ZONES = {
    "a_share": "Asia/Shanghai",
    "hk": "Asia/Hong_Kong",
    "us": "America/New_York",
    "sg": "Asia/Singapore",
}
PRICE_FIELDS = ("open", "close", "high", "low", "prev_close")
# User decision 2026-12-04: accept Tencent US source clocks throughout 16:00–20:00
# ET plus five minutes of publication delay. The price may be an after-hours
# trade, not the official regular-session close. Keep last_close as the report's
# latest-completed-session bucket, with an explicit reason, without bar matching.
TENCENT_US_CLOSE_PUBLICATION_MINUTES = 245
# Same report freshness contract for trades and explicit zero-trade bulletins.
MAX_REPORT_QUOTE_AGE_SECONDS = 20 * 60
# Original five-minute publication allowance, retained by user decision
# 2026-12-04 as the explanation threshold only. Within it, a source clock does
# not warrant an after-hours warning; the 245-minute acceptance window remains.
US_REGULAR_CLOSE_PUBLICATION_MINUTES = 5
US_REGULAR_CLOSE_HOUR = 16  # ET anchor for the user-approved 20:05 cutoff.
# Existing A-share (16:14 publication observed) and HK windows are unchanged.
TENCENT_CLOSE_PUBLICATION_MINUTES = {
    "a_share": 75,
    "hk": 10,
    "us": TENCENT_US_CLOSE_PUBLICATION_MINUTES,
}


def positive(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _nonnegative(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _clock(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("source clock must include timezone")
    return value.astimezone(timezone.utc)


def assess_quote(code, quote, as_of):
    """Classify an unadjusted quote using its exchange session, not date age."""
    observed = _clock(as_of)
    result = {
        "quote_status": "unavailable",
        "quote_as_of": None,
        "quote_observed_at": observed.isoformat(),
        "quote_reason": "报价获取失败",
        "quote_missing_fields": [],
    }
    if not isinstance(quote, dict):
        return result
    identity = str(quote.get("stock_code", code)).upper().replace(".", "-")
    if identity != str(code).upper().replace(".", "-"):
        result["quote_reason"] = "报价标的不匹配"
        return result
    try:
        stamp = _clock(quote.get("quote_time"))
        result["quote_as_of"] = stamp.isoformat()
    except (ValueError, TypeError, OverflowError):
        result["quote_reason"] = "缺少带时区的报价源时间"
        return result
    if quote.get("no_trade"):
        result["quote_reason"] = "尚无成交，未取得可核对的上一交易日收盘"
        return result
    if stamp > observed:
        result["quote_reason"] = "报价源时间在未来"
        return result
    prices = {key: positive(quote.get(key)) for key in PRICE_FIELDS}
    if prices["close"] is None:
        result["quote_reason"] = "价格缺失或无效"
        return result
    low, high = prices["low"], prices["high"]
    if (
        low is not None
        and high is not None
        and (
            low > high
            or not low <= prices["close"] <= high
            or (prices["open"] is not None and not low <= prices["open"] <= high)
        )
    ):
        result["quote_reason"] = "报价高低价关系无效"
        return result
    try:
        market = detect_market(code)
        local = observed.astimezone(ZoneInfo(ZONES[market]))
        session = resolve_market_session(code, as_of=observed)
        # The morning snapshot remains applicable through the lunch break.
        lunch = bool(
            session
            and session.break_start
            and session.break_end
            and session.break_start <= observed < session.break_end
        )
        no_trade_at = quote.get("no_trade_at")
        if (
            market == "a_share"
            and session
            and session.is_open(observed)
            and no_trade_at
            and quote.get("source") == "tencent_historic_close"
        ):
            # Validate the *bulletin* clock at the same age limit as any
            # intraday quote. Only the preceding session supplies the price.
            bulletin = _clock(no_trade_at)
            cutoff = resolve_market_data_cutoff(code, local.date(), as_of=observed)
            if (
                not session.is_open(bulletin)
                or not 0
                <= (observed - bulletin).total_seconds()
                <= MAX_REPORT_QUOTE_AGE_SECONDS
                or stamp != cutoff.session_close
            ):
                result["quote_reason"] = "零成交快照或昨收时间不符"
                return result
            status = "last_close"
            reason = (
                "截至 "
                + bulletin.astimezone(ZoneInfo(ZONES[market])).strftime("%H:%M:%S")
                + " 尚无成交，采用上一交易日未复权收盘"
            )
        elif session and (session.is_open(observed) or lunch):
            reference = session.break_start if lunch else observed
            age = (reference - stamp).total_seconds()
            in_session = session.is_open(stamp) or (
                lunch and stamp == session.break_start
            )
            # Tencent mainland and SGX publish snapshots during the break.
            # Their clocks describe publication, not a lunch-time trade (see
            # 2026-12-14 production evidence in docs/llm/proj4llm.md). Keep the
            # source clock. Never extend this exception across the reopening.
            lunch_publication = (
                lunch
                and session.break_start < stamp <= observed
                and (market, quote.get("source"))
                in (
                    ("a_share", "tencent"),
                    ("sg", "sgx_public_delayed"),
                )
            )
            if not lunch_publication and (
                not in_session or not 0 <= age <= MAX_REPORT_QUOTE_AGE_SECONDS
            ):
                result["quote_reason"] = "报价超出本交易时段或延迟超过20分钟"
                return result
            declared_delayed = quote.get(
                "timestamp_kind"
            ) == "delayed_market_snapshot" or bool(quote.get("delay_seconds"))
            status = "delayed" if lunch or age > 120 or declared_delayed else "realtime"
            reason = "午间休市，采用上午报价" if lunch else ""
            if lunch_publication:
                reason = "午间休市，所示时间为行情源发布时间，非成交时间"
        else:
            cutoff = resolve_market_data_cutoff(code, local.date(), as_of=observed)
            # A recent intraday trade is not evidence of a completed close.
            grace = (
                TENCENT_CLOSE_PUBLICATION_MINUTES.get(market, 0)
                if quote.get("source") == "tencent"
                else 10
                if market == "hk"
                else 0
            )
            upper = cutoff.session_close + timedelta(minutes=grace)
            if market == "us" and quote.get("source") == "tencent":
                # Anchor to the completed session's ET date, including DST and
                # early closes: the after-hours deadline remains 20:05 ET.
                upper = cutoff.session_close.astimezone(
                    ZoneInfo(ZONES[market])
                ).replace(
                    hour=US_REGULAR_CLOSE_HOUR, minute=0, second=0, microsecond=0
                ) + timedelta(minutes=grace)
            if not cutoff.session_close <= stamp <= upper:
                result["quote_reason"] = "缺少最近已完成交易日的收盘报价"
                return result
            status, reason = "last_close", ""
            if quote.get("source") == "tencent_half_day_bar":
                reason = "港股半日市，11:59:59 快照已与当日未复权日线核对，采用日线收盘"
            if quote.get("source") == "tencent_historic_close":
                reason = (
                    "盘前除息参考价已核对，采用上一交易日未复权收盘"
                    if quote.get("ex_cash_confirmed")
                    else "盘前采用上一交易日未复权收盘"
                )
            if market == "us" and stamp > cutoff.session_close + timedelta(
                minutes=US_REGULAR_CLOSE_PUBLICATION_MINUTES
            ):
                reason = "盘后源时间，按最近收盘处理（可能包含盘后成交价）"
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        result["quote_reason"] = "交易日历或时效无法确认：" + type(exc).__name__
        return result
    missing = [field for field in ("open", "prev_close") if prices[field] is None]
    if missing:
        labels = {"open": "开盘", "prev_close": "前收"}
        reason = "；".join(
            filter(None, [reason, "缺少" + "、".join(labels[k] for k in missing)])
        )
    result.update(
        quote_status=status, quote_reason=reason, quote_missing_fields=missing
    )
    return result


def _hk_half_day_bar(code: str, quote: dict, observed: datetime) -> dict:
    """Tencent froze both HK feeds at 11:59:59 on 2026-12-24.

    Only the last second of an actual half session warrants this check.
    Wait out the HK publication window and require the final raw bar.
    Do not widen the live quote clock or treat a normal lunch as a close.
    """
    if (
        quote.get("stock_code") != code
        or quote.get("source") != "tencent"
        or quote.get("no_trade")
        or detect_market(code) != "hk"
    ):
        return quote
    zone = ZoneInfo(ZONES["hk"])
    stamp = _clock(quote.get("quote_time")).astimezone(zone)
    if stamp.strftime("%H:%M:%S") != "11:59:59":
        return quote
    cutoff = resolve_market_data_cutoff(
        code, observed.astimezone(zone).date(), as_of=observed
    )
    close = cutoff.session_close
    grace = timedelta(minutes=TENCENT_CLOSE_PUBLICATION_MINUTES["hk"])
    if stamp + timedelta(seconds=1) != close or observed < close + grace:
        return quote
    from ..data.web_crawler import raw_close_bars

    day = cutoff.effective_end.isoformat()
    (bar,) = [r for r in raw_close_bars(code) if r[0] == day]
    fields = ("open", "close", "high", "low")
    prices = dict(zip(fields, map(positive, bar[1:5]), strict=True))
    if any(v is None or v != positive(quote.get(k)) for k, v in prices.items()):
        return quote
    return dict(
        prices,
        stock_code=code,
        name=quote.get("name"),
        prev_close=positive(quote.get("prev_close")),
        source="tencent_half_day_bar",
        date=day,
        quote_time=close.isoformat(),
        snapshot_time=stamp.isoformat(),
        timestamp_kind="closed_session",
    )


def _preopen_bar(code, quote, observed, config=None):
    """Verify a Tencent reference before the first trade against raw daily bars.

    The mainland feed rolls its clock before continuous trading. Its current
    price may be an auction indication. Only the separately published prior
    close may confirm the last completed bar. Do not reuse any auction OHLC.
    """
    if (
        not isinstance(quote, dict)
        or quote.get("source") != "tencent"
        or quote.get("stock_code") != code
        or detect_market(code) not in ("a_share", "hk")
    ):
        return quote
    stamp = _clock(quote.get("quote_time"))
    zone = ZoneInfo(ZONES[detect_market(code)])
    today = observed.astimezone(zone).date()
    if stamp > observed or stamp.astimezone(zone).date() != today:
        return quote
    session = resolve_market_session(code, as_of=observed)
    if not session:
        return quote
    no_trade = observed >= session.open
    if no_trade and not (
        quote.get("no_trade") is True
        and detect_market(code) == "a_share"
        and session.is_open(observed)
        and session.is_open(stamp)
        and quote.get("close") == quote.get("prev_close")
    ):
        return quote
    from ..data.web_crawler import raw_close_bars

    cutoff = resolve_market_data_cutoff(code, today, as_of=observed)
    previous = resolve_market_data_cutoff(
        code, cutoff.effective_end - timedelta(days=1), as_of=observed
    )
    rows = raw_close_bars(code)
    if no_trade and any(row[0] >= today.isoformat() for row in rows):
        raise ValueError("intraday_bar_conflicts_with_no_trade")

    def bar(day):
        (match,) = [r for r in rows if r[0] == day.isoformat()]
        return match

    current = bar(cutoff.effective_end)
    prices = dict(zip(("open", "close", "high", "low"), map(positive, current[1:5])))
    prices["prev_close"] = positive(bar(previous.effective_end)[2])
    if (
        len(prices) != len(PRICE_FIELDS)
        or None in prices.values()
        or positive(quote.get("prev_close")) is None
    ):
        raise ValueError("preopen_close_conflict")
    reference = positive(quote["prev_close"])
    changed = reference != prices["close"]
    if changed:
        from ..data.dividend_events import DailyDividendEventResolver

        if not DailyDividendEventResolver(config or {}).confirms_fund_ex_cash(
            code, today, prices["close"], reference
        ):
            raise ValueError("unconfirmed_preopen_reference")
    return dict(
        prices,
        no_trade_at=stamp.isoformat() if no_trade else None,
        ex_cash_confirmed=changed,
        stock_code=code,
        name=quote.get("name"),
        date=cutoff.effective_end.isoformat(),
        quote_time=cutoff.session_close.isoformat(),
        source="tencent_historic_close",
        timestamp_kind="closed_session",
    )


def prepare_report_quotes(session, fetch_quote, *, clock=None):
    """Fetch once per configured symbol and freeze one assessment for all sinks.

    Returns a memoized, validated adapter for reference holdings outside the pool.
    Configured failures cannot be retried through the valuation fallback.
    """
    now = clock or (lambda: datetime.now(timezone.utc))
    codes = list(
        dict.fromkeys(
            str(item.get("code", "") if isinstance(item, dict) else item).strip()
            for item in session.config.get("stocks", [])
        )
    )
    raw, fetched = {}, {}
    for code in codes:
        try:
            quote = fetch_quote(code)
            raw[code] = quote
            if isinstance(quote, dict) and quote.get("source") == "tencent":
                try:
                    at = _clock(now())
                    quote = _hk_half_day_bar(code, quote, at)
                    raw[code] = _preopen_bar(code, quote, at, session.config)
                except (
                    ValueError,
                    TypeError,
                    LookupError,
                    OSError,
                    OverflowError,
                ) as exc:
                    # assess_quote still rejects the unconfirmed auction snapshot.
                    logging.getLogger(__name__).warning(
                        "%s 上一交易日收盘校验失败: %s", code, type(exc).__name__
                    )
        except Exception:  # noqa: BLE001 - Isolate each provider failure.
            raw[code] = None
        fetched[code] = _clock(now()).isoformat()
    observed = _clock(now())
    assessments, validated = {}, {}
    for code in codes:
        quote = raw[code]
        quality = assess_quote(code, quote, observed)
        if (
            quality["quote_status"] != "unavailable"
            and quote.get("source") == "sina"
            and quote.get("fallback_reason")
        ):
            quality["quote_reason"] = "；".join(
                filter(
                    None,
                    [
                        f"腾讯{quote['fallback_reason']}，采用新浪报价",
                        quality["quote_reason"],
                    ],
                )
            )
        quality["quote_fetched_at"] = fetched[code]
        assessments[code] = quality
        valid = quality["quote_status"] != "unavailable"
        validated[code] = quote if valid else None
        previous = session.stocks_data.get(code)
        row = previous.dict() if isinstance(previous, StockPriceData) else {}
        # Replace the entire raw-price tuple. No old adjusted field survives.
        row.update(
            {
                field: positive(quote.get(field)) if valid else None
                for field in PRICE_FIELDS
            }
        )
        row.update(
            stock_code=code,
            date=quality["quote_as_of"] if valid else None,
            quote_time=quality["quote_as_of"],
            data_source=None,
            adjustment_type="none",
            quote_source=(quote.get("source") or "provider_quote")
            if isinstance(quote, dict)
            else None,
            volume=_nonnegative(quote.get("volume")) if valid else None,
            amount=_nonnegative(quote.get("amount")) if valid else None,
            turnover=_nonnegative(quote.get("turnover")) if valid else None,
            change=None,
            change_pct=None,
            amplitude=None,
            dividend_yield=None,
            **quality,
        )
        if valid and quote.get("name"):
            row["stock_name"] = quote["name"]
        if valid and row["prev_close"] is not None:
            row["change"] = row["close"] - row["prev_close"]
            row["change_pct"] = row["change"] / row["prev_close"] * 100
        dividend = positive(row.get("dividend_per_share"))
        if valid and dividend is not None:
            row["dividend_yield"] = dividend / row["close"] * 100
        # Direct report assignment intentionally permits missing-price rows.
        # The historical SessionManager still validates complete OHLC bars.
        session.stocks_data[code] = StockPriceData(**row)
    counts = {
        status: sum(q["quote_status"] == status for q in assessments.values())
        for status in STATUSES
    }
    object.__setattr__(
        session,
        "report_quote_quality",
        {
            "as_of": observed.isoformat(),
            "counts": counts,
            "quotes": assessments,
        },
    )

    def valuation_quote(code):
        if code not in validated:
            try:
                value = fetch_quote(code)
                checked = assess_quote(code, value, now())
                validated[code] = (
                    value if checked["quote_status"] != "unavailable" else None
                )
            except Exception:  # noqa: BLE001 - Keep missing valuation explicit.
                validated[code] = None
        return validated[code]

    return valuation_quote
