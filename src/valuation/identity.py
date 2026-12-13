"""Stock-only canonical listings, consistent with XBorder 1.5.1 normalize_listing."""

import re

from ..instruments.classifier import InstrumentType, classify_instrument
from . import Rejected


def resolve(symbol: str) -> dict:
    if not symbol.isascii() or symbol != symbol.strip():
        raise Rejected("invalid_symbol", "parse")
    code = symbol.upper()
    if code == "BRKB":
        raise Rejected(
            "identity_ambiguous", "parse", "请确认是否指伯克希尔 B 股 BRK-B（USD）。"
        )
    if match := re.fullmatch(r"([0-9]{6})(?:\.(SS|SH|SZ|BJ))?", code):
        code, suffix = match.groups()
        venue = (
            "SS"
            if code.startswith(("6", "9"))
            else "BJ"
            if code.startswith(("4", "8"))
            else "SZ"
        )
        if suffix and suffix.replace("SH", "SS") != venue:
            raise Rejected("identity_mismatch", "parse")
        listing, market, currency = f"{code}.{venue}", "A", "CNY"
    elif re.fullmatch(r"[0-9]{1,5}(?:\.HK)?", code):
        code = code.removesuffix(".HK").lstrip("0").zfill(4)
        listing, market, currency = code + ".HK", "HK", "HKD"
    elif re.fullmatch(r"[A-Z]{1,10}(?:[.-][A-Z])?", code):
        listing, market, currency = code.replace(".", "-"), "US", "USD"
        code = listing
    else:
        raise Rejected("invalid_symbol", "parse")
    if classify_instrument(code) != InstrumentType.EQUITY:
        raise Rejected("product_unsupported", "parse", "仅支持股票。")
    return {
        "symbol": listing,
        "market": market,
        "currency": currency,
        "share_class": listing.partition("-")[2] or None,
        "quote_code": code,
    }


def identify(symbol: str) -> dict:
    try:
        return {"requested": symbol, "identity": resolve(symbol)}
    except Rejected as exc:
        if exc.error["code"] not in {"identity_ambiguous", "product_unsupported"}:
            raise
        return {
            "requested": symbol,
            "state": exc.state,
            "error": exc.error,
            "candidates": ["BRK-B"] if exc.state == "needs_clarification" else [],
        }
