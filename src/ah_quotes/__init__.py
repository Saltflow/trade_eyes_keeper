"""A/H and SGX pricing shared by TEK and XBorder. No host, network or storage imports."""

from __future__ import annotations

import re
from calendar import monthrange
from contextlib import nullcontext
from datetime import date, datetime
from math import isfinite

# Keep raw daily/monthly sessions independent of the adjustment service.
KLINE = "https://web.ifzq.gtimg.cn/appstock/app/kline/kline"
ADJUSTED_KLINE = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
EAST_HISTORY = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
# Existing chart lifetime in both hosts. Never renew it by replaying a receipt.
QUOTE_TTL = 15 * 60
SGX_PRICES = "https://api.sgx.com/securities/v1.1?params=nc,n,lt,o,h,l,vl,v,cur,trading_time,pv,c,p,type"


def reit_candidate(raw: str) -> bool:
    """SSE 508xxx / SZSE 180xxx. Issuer metadata still verifies the listing."""
    return bool(
        re.fullmatch(r"(?:508|180)\d{3}(?:\.(?:SH|SS|SZ))?", raw.strip().upper())
    )


def fund_listing(symbol: str) -> tuple[str, str]:
    """One canonical research key and exchange for mainland funds."""
    code = tencent_symbol(symbol)
    if code.startswith("hk"):
        raise ValueError("需要境内基金代码")
    suffix, venue = ("SS", "SSE") if code.startswith("sh") else ("SZ", "SZSE")
    digits = code[2:]
    return (digits if reit_candidate(digits) else f"{digits}.{suffix}", venue)


def daily_close(rows, day: date) -> float:
    """Select exactly the requested closed session, never the latest partial bar."""
    prices = [
        _price(row[1])
        for row in rows
        if str(row[0]).replace("-", "") == day.strftime("%Y%m%d")
    ]
    if len(prices) != 1:
        raise ValueError(f"{day} 收盘价缺失或重复")
    return prices[0]


def tencent_symbol(code: str) -> str:
    """Accept TEK plain codes and listed securities, never change a listing."""
    code = code.strip().upper()
    if re.fullmatch(r"HK[0-9]{1,5}", code):
        code = code[2:]
    if re.fullmatch(r"[0-9]{1,5}(\.HK)?", code):
        return "hk" + code.split(".")[0].zfill(5)
    match = re.fullmatch(r"([0-9]{6})(?:\.(SS|SH|SZ))?", code)
    if match:
        digits, suffix = match.groups()
        market = "sh" if digits.startswith(("5", "6", "9")) else "sz"
        if not suffix or suffix.replace("SS", "SH").lower() == market:
            return market + digits
    raise ValueError(f"不支持或市场冲突的证券代码 {code}")


def east_secid(symbol: str) -> str:
    prefix = {"hk": "116", "sh": "1", "sz": "0"}[symbol[:2]]
    return f"{prefix}.{symbol[2:]}"


def east_params(secid: str, start: str, end: str, *, adjusted: bool) -> dict[str, str]:
    # TEK daily history uses forward adjustment. XBorder needs unadjusted closes.
    return {
        "secid": secid,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "klt": "101",
        "fqt": "1" if adjusted else "0",
        "beg": start,
        "end": end,
        "lmt": "10000",
    }


def east_prices(symbol: str, day: date, fetch) -> tuple[float, dict[date, float]]:
    """Ten years plus current month, daily source for both close and monthly bars."""
    start = day.replace(year=day.year - 10, day=1)
    secid = east_secid(symbol)
    params = east_params(
        secid, start.strftime("%Y%m%d"), day.strftime("%Y%m%d"), adjusted=False
    )
    response = fetch(
        EAST_HISTORY, params=params, headers={"Referer": "https://quote.eastmoney.com/"}
    )
    body = response.payload
    data = body.get("data") or {}
    if (
        response.stale
        or response.refresh_failed
        or body.get("rc") != 0
        or f"{data.get('market')}.{data.get('code')}" != secid
    ):
        raise ValueError(f"{secid} 行情无效、过期或证券不符")
    bars = {}
    previous = None
    price = None
    for row in data.get("klines") or []:
        fields = row.split(",")
        stamp = date.fromisoformat(fields[0])
        if not start <= stamp <= day or (previous and stamp <= previous):
            raise ValueError(f"{secid} 交易日越界或未严格递增")
        previous = stamp
        close = _price(fields[2])
        end = stamp.replace(day=monthrange(stamp.year, stamp.month)[1])
        if end <= day:
            bars[end] = close
        if stamp == day:
            price = close
    if price is None or not bars:
        raise ValueError(f"{secid} 缺 {day} 收盘或已结束月线")
    return price, bars


def kline_params(
    symbol: str, interval: str, count: int, start="", end="", adjustment: str = ""
) -> dict[str, str]:
    return {"param": f"{symbol},{interval},{start},{end},{count},{adjustment}"}


def tencent_rows(body: dict, symbol: str, interval: str, adjustment: str = "") -> list:
    """Keep raw and adjusted bars distinct. Verify the server's instrument key."""
    if not isinstance(body, dict) or body.get("code") != 0:
        raise ValueError(f"腾讯请求失败 {symbol}")
    data = body.get("data")
    values = data.get(symbol) if isinstance(data, dict) else None
    if not isinstance(values, dict):
        raise TypeError(f"腾讯未返回指定证券 {symbol}")
    rows = values.get(adjustment + interval)
    if not isinstance(rows, list):
        raise TypeError(f"腾讯缺少 {symbol} {adjustment}{interval}")
    return rows


def closed_session(schedule, until, observed):
    """Latest completed regular session, including holidays and half days."""
    eligible = schedule.loc[(schedule.index <= until) & (schedule["close"] <= observed)]
    if eligible.empty:
        raise ValueError("no completed exchange session in calendar range")
    return eligible.index[-1], eligible.iloc[-1]["close"]


def _price(value) -> float:
    price = float(value)
    if isinstance(value, bool) or not isfinite(price) or price <= 0:
        raise ValueError("收盘价无效")
    return price


def closed_prices(symbol: str, day: date, fetch) -> tuple[float, dict[date, float]]:
    """Ten recent sessions cover the requested close, 120 months plus current."""

    def series(period, count):
        response = fetch(KLINE, params=kline_params(symbol, period, count))
        if response.stale or response.refresh_failed:
            raise ValueError(f"腾讯 {symbol} {period} 来源过期或刷新失败")
        result = {}
        for row in tencent_rows(response.payload, symbol, period):
            stamp = date.fromisoformat(row[0])
            if stamp in result:
                raise ValueError(f"腾讯 {symbol} {stamp} 重复")
            result[stamp] = _price(row[2])
        return result

    price = series("day", 10).get(day)
    if price is None:
        raise ValueError(f"腾讯缺少 {symbol} {day} 收盘")
    bars = {}
    for stamp, close in series("month", 121).items():
        end = stamp.replace(day=monthrange(stamp.year, stamp.month)[1])
        if end > day:
            continue
        if end in bars or (end == day and price != close):
            raise ValueError(f"腾讯 {symbol} {end} 月线冲突")
        bars[end] = close
    if not bars:
        raise ValueError(f"腾讯 {symbol} 无已结束月线")
    return price, bars


def exchange_calendar(name: str, year: int):
    from packaging.version import Version

    # Import lazily: unrelated report and service paths do not need calendars.
    try:
        import exchange_calendars
    except ImportError as exc:
        raise ValueError(
            "exchange-calendars>=4.13.1,<5 is required for market data cutoffs"
        ) from exc
    version = exchange_calendars.__version__
    if not Version("4.13.1") <= Version(version) < Version("5"):
        raise ValueError(
            f"unsupported exchange-calendars version {version}; requires >=4.13.1,<5"
        )
    # Include the prior year so January holidays can resolve to December.
    # Calendars with unpublished/out-of-bounds holidays must fail closed.
    calendar = exchange_calendars.get_calendar(
        name, start=date(year - 1, 1, 1), end=date(year, 12, 31)
    )
    return calendar, version


def session_cutoff(market: str, observed: datetime) -> tuple[date, datetime]:
    """XBorder uses the same closed-session rule as the TEK scheduler."""
    import pandas as pd

    name, zone = {"HK": ("XHKG", "Asia/Hong_Kong"), "A": ("XSHG", "Asia/Shanghai")}[
        market
    ]
    now = pd.Timestamp(observed).tz_convert("UTC")
    today = now.tz_convert(zone).date()
    cal, _ = exchange_calendar(name, today.year)
    label, close = closed_session(cal.schedule, pd.Timestamp(today), now)
    return label.date(), close.to_pydatetime()


def usable_receipt(retrieved_at: str, close: datetime, now: datetime) -> bool:
    """A pre-close snapshot stays intraday even within the quote TTL."""
    try:
        stamp = datetime.fromisoformat(retrieved_at)
        return stamp >= close and 0 <= (now - stamp).total_seconds() <= QUOTE_TTL
    except (ValueError, TypeError):
        return False


def failure_reason(error: Exception) -> str:
    """Keep upstream status codes without returning a signed URL or a raw body."""
    message = str(error)
    status = re.search(r"\b([45][0-9]{2})\b", message)
    if status:
        return "HTTP " + status[1]
    if "://" in message:
        if "timed out" in message.casefold():
            return "连接超时"
        if "RemoteDisconnected" in message or "Connection aborted" in message:
            return "上游断开连接"
        return "资料请求失败"
    return (message or type(error).__name__)[:140]


def resolve_close(
    listing: str,
    currency: str,
    day: date,
    tencent,
    yahoo,
    eastmoney=None,
    *,
    attempt=nullcontext,
):
    """Never combine one provider's close with another provider's monthly bars."""
    symbol = tencent_symbol(listing)
    if currency != ("HKD" if symbol.startswith("hk") else "CNY"):
        raise ValueError(f"{listing} 报价币种与市场不符")
    failures = []
    providers = [("腾讯", tencent), ("Yahoo", yahoo)]
    if eastmoney is not None:
        providers.append(("东方财富", eastmoney))
    for source, fetch in providers:
        try:
            with attempt():
                chart = fetch()
                if tencent_symbol(chart.symbol) != symbol or chart.currency != currency:
                    raise ValueError("证券代码或币种不一致")
                if chart.current_date != day:
                    raise ValueError(f"报价日 {chart.current_date} 与收盘日 {day} 不符")
                _price(chart.current_price)
                return chart, failures
        except (
            ValueError,
            LookupError,
            TypeError,
            OSError,
            RuntimeError,
            OverflowError,
            AttributeError,
        ) as exc:
            failures.append(f"{source} {failure_reason(exc)}")
    raise ValueError(f"{listing} {day} 行情不可用，" + "，".join(failures))


def sgx_receipt(symbol: str, row: dict, cutoff: str, retrieved: str) -> dict:
    """Official history or the exchange's exact end-of-session snapshot."""
    import hashlib
    import json

    from zoneinfo import ZoneInfo

    zone = ZoneInfo("Asia/Singapore")
    stamp = datetime.fromisoformat(row["quote_time"])
    fetched = datetime.fromisoformat(retrieved)
    category, name = {
        "C38U.SI": ("reits", "CapLand IntCom T"),
        "G3B.SI": ("etfs", "Amova STI ETF S$D"),
    }[symbol]
    if not (
        row["stock_code"] == symbol
        and row["currency"] == "SGD"
        and row["name"] == name
        and row["source"] == "sgx_public_delayed"
        and row["date"] == stamp.date().isoformat()
        and stamp.isoformat() == cutoff
        # SGX calendar includes the closing routine and trade-at-close.
        # TEK selects the exact regular or half-day session for this date.
        and stamp.strftime("%H:%M:%S") in {"17:16:00", "12:16:00"}
        and stamp.utcoffset() == stamp.astimezone(zone).utcoffset()
        and stamp <= fetched <= datetime.now(zone)
        and all(
            type(row[k]) in (float, int) and isfinite(row[k])
            for k in ("low", "open", "high", "close")
        )
        and 0 < row["low"] <= min(row["close"], row["open"])
        and max(row["close"], row["open"]) <= row["high"]
    ):
        raise ValueError("SGX closed session or listing mismatch")
    url = f"https://api.sgx.com/securities/v1.1/charts/historic/{category}/code/{symbol[:-3]}/1y"
    if row.get("timestamp_kind") == "delayed_market_snapshot":
        if not (
            fetched.astimezone(zone).date() == stamp.date()
            and row["prev_close"] == row["previous_history_close"] > 0
            and row["volume"] > 0
            and row["previous_history_day"] < row["date"]
        ):
            raise ValueError("SGX final snapshot conflicts with prior close")
        url = SGX_PRICES
    digest = hashlib.sha256(json.dumps(row, sort_keys=True, allow_nan=False).encode())
    return {
        "url": url,
        "sha256": digest.hexdigest(),
        "retrieved": retrieved,
        "cutoff": cutoff,
        "row": row,
    }
