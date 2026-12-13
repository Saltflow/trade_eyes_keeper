"""Canonical listings. Fund and stock identities must never share a job key."""

from __future__ import annotations

import re

from ..instruments.classifier import InstrumentType, classify_instrument
from . import Rejected


def fund_product(symbol: str) -> str | None:
    code = symbol.upper().split(".")[0]
    if symbol.upper() == "C38U.SI":
        return "reit"
    if symbol.upper() == "G3B.SI":
        return "etf"
    if not re.fullmatch(r"\d{6}(?:\.(?:SH|SS|SZ))?|[A-Z]+", symbol.upper()):
        return None
    kind = classify_instrument(code)
    if kind == InstrumentType.REIT:
        return "reit"
    return "etf" if kind != InstrumentType.EQUITY else None


def _fund(symbol: str, product: str) -> dict:
    code, _, suffix = symbol.partition(".")
    if symbol.endswith(".SI"):
        listing, market, currency = symbol, "SG", "SGD"
    elif code.isdigit():
        venue = "SS" if code.startswith("5") else "SZ"
        if suffix and suffix.replace("SH", "SS") != venue:
            raise Rejected("identity_mismatch", "parse")
        listing = code if product == "reit" else f"{code}.{venue}"
        market, currency = "A", "CNY"
    else:
        listing, market, currency = symbol, "US", "USD"
    if listing == "518660.SS":
        raise Rejected(
            "not_valued", "parse", "黄金 ETF 仅有净值参考，不估值，不能挂线。"
        )
    return {
        "symbol": listing,
        "market": market,
        "currency": currency,
        "product": product,
        "quote_code": code if market == "A" else listing,
    }


def resolve(symbol: str, product: str = "stock") -> dict:
    if not symbol.isascii() or symbol != symbol.strip():
        raise Rejected("invalid_symbol", "parse")
    code = symbol.upper()
    kind = fund_product(code)
    if kind or product != "stock":
        if kind != product:
            raise Rejected("product_unsupported", "parse", "代码与指定的产品类型不符。")
        return _fund(code, product)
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


def identify(symbol: str, product: str = "stock") -> dict:
    try:
        return {"requested": symbol, "identity": resolve(symbol, product)}
    except Rejected as exc:
        if exc.error["code"] not in {
            "identity_ambiguous",
            "product_unsupported",
            "not_valued",
        }:
            raise
        return {
            "requested": symbol,
            "state": exc.state,
            "error": exc.error,
            "candidates": ["BRK-B"] if exc.state == "needs_clarification" else [],
        }
