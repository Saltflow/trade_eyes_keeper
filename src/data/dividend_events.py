"""Current dividend events for the daily-report event feed.

Public schedules and pending-report views share the same source parsers.
Historical corporate-action contracts remain unchanged; public dates can also
be used by the existing durable report trigger.
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import math
import re
import time
import unicodedata
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from typing import Any, Callable, Iterable
from urllib.parse import urljoin

import pandas as pd
import requests
from bs4 import BeautifulSoup
from zoneinfo import ZoneInfo

from ..utils.etf_detector import is_etf, is_reit
from .etf_valuation import ETF_VALUATION_REFERENCES

logger = logging.getLogger(__name__)


FUND_DISTRIBUTION_URL = "https://fundf10.eastmoney.com/fhsp_{code}.html"
ETNET_HK_DIVIDEND_URL = (
    "https://content.etnet.com.hk/content/firstshanghai/tc/quote_dividend.php?"
    "code={code}"
)
YAHOO_QUOTE_URL = "https://finance.yahoo.com/quote/{ticker}/"
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"

DIVIDEND_PENDING = "未除权"
DIVIDEND_EX_UNPAID = "已除权未派息"


# The round-1 report policy approved on 2026-12-03 recognizes only these
# explicit currencies. Bare dollars/yuan are deliberately not currency evidence.
HK_CASH_CURRENCIES = {
    "港元": "HKD",
    "港币": "HKD",
    "港幣": "HKD",
    "HKD": "HKD",
    "美元": "USD",
    "美金": "USD",
    "USD": "USD",
    "人民币": "CNY",
    "人民幣": "CNY",
    "CNY": "CNY",
    "RMB": "CNY",
}
_HK_CURRENCY = re.compile(
    r"港元|港币|港幣|美元|美金|人民币|人民幣|"
    r"(?<![A-Za-z])(?:HKD|USD|CNY|RMB)(?![A-Za-z])",
    re.IGNORECASE,
)
_HK_NO_DIVIDEND = re.compile(r"不(?:派|宣派|分派|支付)|無股息|无股息")
_HK_NONCASH = re.compile(
    r"以股代息|實物分[派配]|实物分[派配]|\bscrip\b|in.kind", re.IGNORECASE
)
_HK_MISSING_AMOUNT = re.compile(
    r"待(?:定|公告|公[佈布]|確[定認]|确[定认])|未(?:定|公[佈布]|披露)|tba|tbd",
    re.IGNORECASE,
)
_HK_ALTERNATIVE = re.compile(r"或者|或|\bor\b", re.IGNORECASE)
_HK_ADDITION = re.compile(r"另加|加上|以及|及|加|與|与|和|\+|\band\b", re.IGNORECASE)
_HK_SHARE_UNIT = re.compile(r"每\s*(10|十|1|一)?\s*[股份]")
_HK_NUMBER = re.compile(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?|\.[0-9]+")
_HK_CASH_LABEL = re.compile(
    r"第[一二三四五六七八九十百零〇0-9]+次|"
    r"(?:中期|末期|普通|特[別别])(?:股息|息)|股息|派息|收益分派|分[紅红]|"
    r"現金|现金|替代|選擇|选择|金額|金额|總額|总额|合計|合计|總計|总计|派[發发]?|"
    r"\b(?:interim|final|special|ordinary|cash|dividend|total)\b",
    re.IGNORECASE,
)


def _hk_cash_operand(
    text: str, default_shares: int
) -> tuple[Fraction | None, str | None, str]:
    """Parse one explicit cash amount, never a valid prefix of a bad number."""
    matches = list(_HK_CURRENCY.finditer(text))
    currencies = {HK_CASH_CURRENCIES[m.group().upper()] for m in matches}
    currency = next(iter(currencies)) if len(currencies) == 1 else None
    if len(matches) != 1:
        reason = "unclear_components" if matches else "unknown_currency"
        if not matches and not re.search(r"[0-9$]|nan|inf", text, re.IGNORECASE):
            reason = "source_amount_missing"
        return None, currency, reason
    match = matches[0]
    prefix, tail = text[: match.start()], text[match.end() :].strip()
    # Only payment labels and explicit share units may precede the currency.
    # A deny-list of range/estimate words would silently accept new qualifiers,
    # reference prices or a negative sign on the other side of the currency.
    prefix_labels = _HK_CASH_LABEL.sub("", _HK_SHARE_UNIT.sub("", prefix))
    if prefix_labels.strip(" \t\r\n,:：;；()（）"):
        return None, currency, "ambiguous_amount_prefix"
    # A value must immediately follow its currency. Consume the entire numeric
    # token before validating: -1, 1-2, 1e3, 1.2.3 and 1,23 must not become 1.
    number = re.match(r"[:：]?\s*([^\s\u3400-\u9fff()（）;；/／]+)", tail)
    if number is None:
        reason = (
            "source_amount_missing"
            if not tail
            or (_HK_MISSING_AMOUNT.search(tail) and not re.search(r"[0-9]", tail))
            else "invalid_amount"
        )
        return None, currency, reason
    token = number.group(1)
    # English cents may be attached directly to a decimal.
    attached_cents = re.fullmatch(r"(.+?)(cents?)", token, re.IGNORECASE)
    if attached_cents:
        token = attached_cents.group(1)
    if not _HK_NUMBER.fullmatch(token):
        reason = (
            "source_amount_missing"
            if _HK_MISSING_AMOUNT.fullmatch(token)
            else "invalid_amount"
        )
        return None, currency, reason
    remainder = tail[number.end() :].strip()
    minor = re.match(r"(?:仙|分|cents?\b)", remainder, re.IGNORECASE)
    if minor:
        remainder = remainder[minor.end() :].strip()
    elif remainder.startswith("元"):
        remainder = remainder[1:].strip()
    units = list(_HK_SHARE_UNIT.finditer(prefix + " " + remainder))
    if re.search(r"每[^;；]*[股份]", _HK_SHARE_UNIT.sub("", prefix + " " + remainder)):
        return None, currency, "unsupported_share_unit"
    shares = {10 if m.group(1) in {"10", "十"} else 1 for m in units}
    if len(shares) > 1:
        return None, currency, "conflicting_share_units"
    denominator = next(iter(shares)) if shares else default_shares
    remainder = re.sub(r"[/／]?\s*" + _HK_SHARE_UNIT.pattern, "", remainder)
    remainder = remainder.strip(" ,，;；。()（）")
    # Only grammatical trailing labels are accepted. Unknown suffixes can be
    # ranges, estimates, a second unlabelled amount or a different unit.
    if remainder not in {"", "股息", "現金", "现金", "派息"}:
        return None, currency, "invalid_amount"
    try:
        value = Fraction(token.replace(",", ""))
    except ValueError:
        # Python's integer conversion limit is not evidence of a cash amount.
        return None, currency, "unrepresentable_amount"
    if value <= 0:
        return None, currency, "nonpositive_amount"
    # Unit identities, not valuation gates: 100 cents = 1 major unit;
    # a declared per-ten-share amount must be divided by ten.
    if minor or attached_cents:
        value /= 100
    return value / denominator, currency, "parsed"


def _hk_cash_description(description: str) -> dict[str, object] | None:
    """Interpret the approved, explicit cash grammar; None means noncash/no pay.

    Unknown text retains a dated event with an unknown amount. This is distinct
    from a source explicitly withholding the amount. Diagnostics retain the
    original text and survive both resolver entry points.
    """
    text = unicodedata.normalize("NFKC", description).strip()
    # Remove negative clauses before checking stock/cash alternatives, so a
    # rejected stock option cannot suppress a separate cash special dividend.
    clauses = re.split(r"但是|但|然而|惟|[;；。]|[,，](?![0-9])", text)
    positive = [
        part.strip()
        for part in clauses
        if part.strip() and not _HK_NO_DIVIDEND.search(part)
    ]
    if not positive:
        return None
    text = ";".join(positive)
    needs_cash_option = bool(_HK_NONCASH.search(text))
    if needs_cash_option:
        cash_option = re.search(r"現金|现金", text)
        if cash_option is None or re.search(
            r"(?:非|無|无|不提供|不設|不设)\s*(?:現金|现金)", text
        ):
            return None
        # A stock reference price/valuation is not a cash payment choice.
        if not re.search(
            r"(?:現金|现金).*(?:替代|選擇|选择|或.*以股代息)|(?:或|替代|選擇|选择).*(?:現金|现金)|(?:現金|现金)(?:股息|分派|派息)",
            text,
        ):
            return None
        text = text[cash_option.start() :]
        text = re.sub(r"(?:或|可選擇|可选择)以股代息\s*$", "", text)
    # An explicitly declared total is authoritative, its 'including' breakdown
    # is not another payment. Without a total label, do not assume this relation.
    breakdown = re.search(r"其中|包括", text)
    unclear_breakdown = False
    if breakdown and re.search(
        r"總[額計]|总[额计]|合計|合计", text[: breakdown.start()]
    ):
        unclear_breakdown = bool(
            re.search(r"[;；](?:另派|另付|另加)|額外|额外", text[breakdown.end() :])
        )
        text = text[: breakdown.start()].rstrip(" ,，;；()（）")
    known = {HK_CASH_CURRENCIES[m.group().upper()] for m in _HK_CURRENCY.finditer(text)}
    preferred = (
        "HKD" if "HKD" in known else next(iter(known)) if len(known) == 1 else None
    )
    first_currency = _HK_CURRENCY.search(text)
    leading_unit = _HK_SHARE_UNIT.match(text)
    unsupported_global_unit = bool(
        re.match(r"每[^;；]*?[股份]", text) and not leading_unit
    )
    global_shares = (
        10
        if leading_unit and first_currency and leading_unit.group(1) in {"10", "十"}
        else 1
    )
    alternatives = []
    for alternative in _HK_ALTERNATIVE.split(text):
        terms = [
            _hk_cash_operand(part.strip(" ,，;；"), global_shares)
            for part in _HK_ADDITION.split(alternative)
        ]
        term_currencies = {currency for _, currency, _ in terms}
        currency = next(iter(term_currencies)) if len(term_currencies) == 1 else None
        reasons = [reason for value, _, reason in terms if value is None]
        if len(term_currencies) != 1:
            alternatives.append((None, None, "mixed_component_currencies"))
        elif reasons:
            reason = (
                "source_amount_missing"
                if set(reasons) == {"source_amount_missing"}
                else next(r for r in reasons if r != "source_amount_missing")
            )
            alternatives.append((None, currency, reason))
        else:
            alternatives.append(
                (sum((value for value, _, _ in terms), Fraction()), currency, "parsed")
            )
    selected = [item for item in alternatives if preferred and item[1] == preferred]
    # Only an explicit HKD alternative resolves a multi-currency choice.
    # Invalid HKD never falls back to the other leg; mixed additive currencies
    # cannot be resolved by selecting only the HKD component.
    reason, cash = "ambiguous_currency", None
    if (
        preferred
        and selected
        and (preferred == "HKD" or len(selected) == len(alternatives))
    ):
        failures = [item[2] for item in selected if item[0] is None]
        values = {item[0] for item in selected}
        if failures:
            reason = (
                "source_amount_missing"
                if set(failures) == {"source_amount_missing"}
                else next(r for r in failures if r != "source_amount_missing")
            )
        elif len(values) != 1:
            reason = "conflicting_alternatives"
        else:
            try:
                cash = float(selected[0][0])
            except OverflowError:
                cash = None
            if cash is None or not math.isfinite(cash) or cash <= 0:
                reason, cash = "unrepresentable_amount", None
            else:
                reason = "parsed"
    elif len(alternatives) == 1:
        reason = alternatives[0][2]
    if len(alternatives) > 1 and any(item[1] is None for item in alternatives):
        cash, reason = None, "unclear_alternatives"
    if unsupported_global_unit:
        cash, reason = None, "unsupported_share_unit"
    if unclear_breakdown:
        cash, reason = None, "unclear_components"
    if needs_cash_option and cash is None:
        return None
    return {
        "cash_per_share": cash,
        "currency": preferred,
        "cash_parse": {
            "status": "parsed"
            if reason == "parsed"
            else "source_amount_missing"
            if reason == "source_amount_missing"
            else "parse_failed",
            "reason": reason,
            "raw_text": description,
        },
    }


def _as_date(value: object) -> date | None:
    """Parse only explicit calendar dates; never infer a payment date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for pattern in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return (
                datetime.strptime(text[:10], pattern)
                .replace(tzinfo=timezone.utc)
                .date()
            )
        except ValueError:
            continue
    return None


def _finite_positive(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if pd.notna(number) and number > 0 else None


def _event_status(
    ex_date: date | None, payment_date: date | None, as_of: date, *,
    public=False, include_ex_date_only=False
) -> str | None:
    """Classify only the two actionable stages requested by the report."""
    if public and include_ex_date_only and ex_date is not None and payment_date is None:
        return "公开除权计划（派息日待确认/缺少）"
    if public and payment_date is not None:
        return "公开派息计划"
    if ex_date is None or payment_date is None:
        return None
    if as_of < ex_date:
        return DIVIDEND_PENDING
    if payment_date is not None and ex_date <= as_of < payment_date:
        return DIVIDEND_EX_UNPAID
    return None


SGX_DIVIDEND_SOURCE = "sgx_dividend_detail"
_SGX_DIVIDEND_TITLE = re.compile(
    r"Cash Dividend\s*/\s*Distribution|Capital Distribution", re.IGNORECASE
)
# Official SGX tax-component vocabulary, corroborated by the captured C38U
# 2026-08-12 notice (2.04 = 1.80 + 0.19 + 0.05 cents). This is a structural
# candidate relationship, not permission to add actions sharing dates. Even a
# complete set, identical period/year/record and shared attachment NAME require
# explicit notice evidence of additive amounts. Unknown sets fail closed. No
# ticker, amount, tax percentage or fixed attachment name participates here.
# Only multi-component candidates require the narrow official notice check below.
_SGX_TAX_COMPONENTS = frozenset(
    {
        ("capital", "tax not applicable"),
        ("cash_mandatory", "tax exempted"),
        ("cash_choice", "payment rate in gross"),
    }
)
_SGX_EVENT_METADATA = (
    "plan_id",
    "security_identity",
    "component_refs",
    "components",
    "source_url",
    "source_urls",
    "published_at",
    "record_date",
    "distribution_period",
    "financial_year_end",
    "merge_evidence",
    "cancelled",
)


class _SGXDividendError(ValueError):
    """Stable diagnostics without copying arbitrary provider response bodies."""

    def __init__(self, reason: str, **context: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.context = context


def _sgx_field(fields: dict, key: str, *, required: bool = True) -> str:
    values = fields.get(key, [])
    if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
        raise _SGXDividendError("invalid_field", field=key)
    missing = {"", "not applicable", "n/a", "-"}
    if any(v.strip().casefold() in missing for v in values) and any(
        v.strip().casefold() not in missing for v in values
    ):
        raise _SGXDividendError("incomplete_repeated_field", field=key)
    unique = {
        " ".join(v.split())
        for v in values
        if v.strip().casefold() not in {"", "not applicable", "n/a", "-"}
    }
    if len(unique) > 1:
        raise _SGXDividendError("conflicting_field", field=key)
    if not unique:
        if required:
            raise _SGXDividendError("missing_field", field=key)
        return ""
    return unique.pop()


def _sgx_day(fields: dict, key: str, *, required: bool = True) -> str:
    value = _sgx_field(fields, key, required=required)
    if not value:
        return ""
    try:
        if not re.fullmatch(r"[0-9]{2}/[0-9]{2}/[0-9]{4}", value):
            raise ValueError
        return (
            datetime.strptime(value, "%d/%m/%Y")
            .replace(tzinfo=timezone.utc)
            .date()
            .isoformat()
        )
    except ValueError as exc:
        raise _SGXDividendError("invalid_date", field=key) from exc


def _sgx_published(item: dict) -> datetime:
    try:
        value = datetime.fromisoformat(item["published_at"])
        if value.tzinfo is None:
            raise ValueError
        return value.astimezone(timezone.utc)
    except (KeyError, TypeError, ValueError) as exc:
        raise _SGXDividendError("invalid_publication_time") from exc


def _sgx_amount(fields: dict) -> tuple[Fraction, str]:
    amounts = []
    for key in (
        "declared dividend/ distribution rate (per share/ unit)",
        "gross rate (per share)",
    ):
        value = _sgx_field(fields, key, required=False)
        if not value:
            continue
        match = re.fullmatch(r"([A-Z]{3})\s+([0-9]+(?:\.[0-9]+)?)", value)
        if not match:
            reason = (
                "missing_currency"
                if re.fullmatch(r"[0-9.]+", value)
                else "invalid_rate"
            )
            raise _SGXDividendError(reason, field=key)
        try:
            amount = Fraction(match.group(2))
            usable = math.isfinite(float(amount)) and float(amount) > 0
        except (OverflowError, ValueError):
            usable = False
        if not usable:
            raise _SGXDividendError("invalid_rate", field=key)
        amounts.append((amount, match.group(1)))
    if not amounts:
        raise _SGXDividendError("missing_rate")
    if len(set(amounts)) != 1:
        raise _SGXDividendError("declared_gross_conflict")
    actual = _sgx_field(fields, "gross rate status", required=False)
    if actual and actual.casefold() != "actual rate":
        raise _SGXDividendError("non_actual_rate")
    return amounts[0]


def _sgx_component(detail: dict, *, include_ex_date_only=False) -> dict:
    """Interpret only the selected version's official structured fields."""
    fields = detail["fields"]
    title = _sgx_field(fields, "announcement title")
    if not _SGX_DIVIDEND_TITLE.search(title):
        raise _SGXDividendError("unsupported_action")
    status = _sgx_field(fields, "status").casefold()
    ref = _sgx_field(fields, "corporate action reference")
    base = {
        "ref": ref,
        "source_url": detail["url"],
        "published_at": detail["published_at"],
        "security_identity": deepcopy(detail["security_identity"]),
    }
    if status in {"cancelled", "canceled", "withdrawn", "cancellation", "withdrawal"}:
        return {
            **base,
            "cancelled": True,
            "ex_date": _sgx_day(fields, "ex date", required=False),
            "payment_date": _sgx_day(fields, "pay date", required=False),
        }
    if status not in {"new", "replacement"}:
        raise _SGXDividendError("unsupported_status")
    if re.search(
        r"\b(?:cancelled|canceled|cancellation|withdrawn|withdrawal)\b",
        title,
        re.IGNORECASE,
    ):
        raise _SGXDividendError("conflicting_cancellation_status")
    amount, currency = _sgx_amount(fields)
    ex_date = _sgx_day(fields, "ex date")
    payment_date = _sgx_day(fields, "pay date", required=not include_ex_date_only)
    if payment_date and payment_date < ex_date:
        raise _SGXDividendError("invalid_date_order")
    period = _sgx_field(fields, "dividend/ distribution period", required=False)
    if period:
        dates = re.fullmatch(r"([0-9/]+) TO ([0-9/]+)", period, re.IGNORECASE)
        if not dates:
            raise _SGXDividendError("invalid_distribution_period")
        start = _sgx_day({"start": [dates.group(1)]}, "start")
        end = _sgx_day({"end": [dates.group(2)]}, "end")
        if start > end:
            raise _SGXDividendError("invalid_distribution_period")
        period = start + "/" + end
    kind = (
        "capital"
        if "capital distribution" in title.casefold()
        else "cash_choice"
        if "choice" in title.casefold()
        else "cash_mandatory"
        if "mandatory" in title.casefold()
        else "cash"
    )
    return {
        **base,
        "cancelled": False,
        "kind": kind,
        "amount": amount,
        "cash_per_share": float(amount),
        "currency": currency,
        "ex_date": ex_date,
        "payment_date": payment_date,
        "record_date": _sgx_day(fields, "record date", required=False),
        "distribution_period": period,
        "financial_year_end": _sgx_day(fields, "financial year end", required=False),
        "distribution_number": _sgx_field(
            fields, "dividend/ distribution number", required=False
        ),
        "payment_type": _sgx_field(fields, "payment type", required=False).casefold(),
        "attachments": deepcopy(detail.get("attachments", [])),
        "rate_status": _sgx_field(fields, "gross rate status", required=False),
    }


def _sgx_notice_proof(text: str, members: list[dict]) -> dict:
    """Recognize explicit totals/compositions, never infer them from nearby numbers.

    This is only multi-component official attachment verification, not general
    document extraction. It does not use an LLM. Unknown wording fails closed.
    Bare cents inherit currency only from the directly linked official rates;
    geography, issuer names and tax boilerplate are not currency evidence.
    """
    text = " ".join(text.replace("\u00ad", "").split())
    text = text.translate(str.maketrans({"’": "'", "“": '"', "”": '"'}))
    number = r"[0-9]+(?:\.[0-9]+)?"
    unit = r"(?:[A-Za-z]+ )?cents"
    day = r"[0-9]{1,2} [A-Za-z]+ [0-9]{4}"
    composition = (
        r"comprises the three components of: "
        rf"\(a\) taxable income distribution of (?P<taxable>{number}) "
        rf"(?P<taxable_unit>{unit}); "
        rf"\(b\) tax-exempt income distribution of (?P<exempt>{number}) "
        rf"(?P<exempt_unit>{unit}); and "
        rf"\(c\) capital distribution of (?P<capital>{number}) "
        rf"(?P<capital_unit>{unit})\."
    )
    # Recognize complete affirmative declaration structures, including the
    # bridge between total and composition. Never join unrelated paragraphs or
    # accept a numeric substring of a negated/qualified declaration.
    issuer = r"[A-Za-z0-9 .&-]+"
    notice = re.compile(
        rf"\bwill be closed on (?P<record>{day}) at [0-9]{{1,2}}\.[0-9]{{2}} "
        r'[ap]\.m\. \(the "Record Date"\) '
        rf"to determine entitlements of holders of units in {issuer} "
        r'\("Units" and holders of Units, "Unitholders"\) '
        rf"to {issuer}'s distribution of (?P<total>{number}) (?P<unit>{unit}) "
        rf"per Unit for the period from (?P<start>{day}) to (?P<end>{day}) "
        r'\(the "Distribution"\)\. Unitholders whose securities accounts with '
        r'(?:The Central Depository \(Pte\) Limited \("CDP"\)|CDP) '
        r"are credited with Units as at the Record Date will be entitled to "
        rf"the Distribution to be paid on (?P<pay>{day})\. This Distribution "
        + composition,
        re.IGNORECASE,
    )
    advanced = re.compile(
        r"\bis pleased to announce that the actual (?:Advanced|Cumulative) "
        r"Distribution per unit "
        rf'in {issuer} \("Unit"\) for the period from '
        rf"(?P<start>{day}) to (?P<end>{day}) "
        r"(?:\(being the date immediately prior to the date on which the New Units "
        r"are issued\) )?"
        rf"is (?P<total>{number}) (?P<unit>{unit}) which " + composition,
        re.IGNORECASE,
    )
    claims = [m.groupdict() for p in (notice, advanced) for m in p.finditer(text)]
    if not claims:
        raise _SGXDividendError("attachment_explicit_composition_missing")
    # Refuse multiple conflicting declarations, even if one matches the detail.
    if any(c != claims[0] for c in claims):
        raise _SGXDividendError("attachment_conflicting_declarations")
    total = parts = claims[0]
    start, end = (
        datetime.strptime(total[k], "%d %B %Y").replace(tzinfo=timezone.utc)
        for k in ("start", "end")
    )
    period = start.date().isoformat() + "/" + end.date().isoformat()
    if any(m["distribution_period"] != period for m in members):
        raise _SGXDividendError("attachment_period_mismatch")
    for field, key in (("pay", "payment_date"), ("record", "record_date")):
        if total.get(field):
            parsed_day = datetime.strptime(total[field], "%d %B %Y").replace(
                tzinfo=timezone.utc
            )
            if any(m[key] != parsed_day.date().isoformat() for m in members):
                raise _SGXDividendError("attachment_" + key + "_mismatch")
    units = [
        total["unit"],
        *(parts[k + "_unit"] for k in ("taxable", "exempt", "capital")),
    ]
    currencies = {m["currency"] for m in members}
    if currencies != {"SGD"} or any(
        u.casefold() not in {"cents", "singapore cents"} for u in units
    ):
        raise _SGXDividendError("attachment_currency_ambiguous")
    roles = {"cash_choice": "taxable", "cash_mandatory": "exempt", "capital": "capital"}
    values = {key: Fraction(parts[key]) / 100 for key in roles.values()}
    amount = Fraction(total["total"]) / 100
    # Fraction comparison is exact, including differences smaller than one cent.
    if (
        amount <= 0
        or sum(values.values(), Fraction()) != amount
        or any(values[roles[m["kind"]]] != m["amount"] for m in members)
    ):
        raise _SGXDividendError("attachment_rate_mismatch")
    return {
        "distribution_period": period,
        "currency": "SGD",
        "currency_basis": (
            "official_attachment"
            if all(u.casefold() == "singapore cents" for u in units)
            else "unanimous_directly_linked_official_detail_rates"
        ),
        "unit": "cents_per_unit",
        "total_cents": total["total"],
        "total_per_share": float(amount),
        "total_exact_fraction": str(amount),
        "components": [
            {
                "ref": m["ref"],
                "kind": m["kind"],
                "cents": parts[roles[m["kind"]]],
                "cash_per_share": float(values[roles[m["kind"]]]),
                "exact_fraction": str(values[roles[m["kind"]]]),
            }
            for m in sorted(members, key=lambda c: c["ref"])
        ],
    }


def _sgx_distribution_rows(
    code: str, components: list[dict], verify_notice: Callable
) -> list[dict]:
    """Keep distinct plans separate and require evidence before adding refs."""
    groups: dict[tuple, list[dict]] = {}
    cancellations, active = [], []
    for component in components:
        if component["cancelled"]:
            cancellations.append(component)
        else:
            active.append(component)
    # Discover candidate links before splitting on plan fields. Otherwise three
    # conflicting currencies/dates can turn one candidate into three apparent
    # singleton actions and bypass notice verification entirely. A common
    # attachment name is only a reason to check consistency, never additivity.
    linked: dict[tuple, list[dict]] = {}
    for component in active:
        if not component["distribution_period"]:
            continue
        for name in {a.get("name") for a in component["attachments"] if a.get("name")}:
            key = (
                component["security_identity"]["isin_code"],
                component["distribution_period"],
                name,
            )
            linked.setdefault(key, []).append(component)
    for related in linked.values():
        if len(related) > 1 and any(
            len({c[key] for c in related}) != 1
            for key in (
                "ex_date",
                "payment_date",
                "currency",
                "record_date",
                "financial_year_end",
                "distribution_number",
            )
        ):
            raise _SGXDividendError(
                "unproven_component_relationship",
                component_refs=",".join(sorted(c["ref"] for c in related)),
            )
    for component in active:
        key = (
            component["security_identity"]["isin_code"],
            component["ex_date"],
            component["payment_date"],
            component["currency"],
        )
        groups.setdefault(key, []).append(component)
    plans = []
    for same_dates in groups.values():
        if len(same_dates) == 1:
            plans.append((same_dates, {"rule": "single_official_action"}))
            continue
        if any(not c["distribution_period"] for c in same_dates):
            raise _SGXDividendError(
                "ambiguous_distribution_plan",
                component_refs=",".join(sorted(c["ref"] for c in same_dates)),
            )
        by_period: dict[tuple, list[dict]] = {}
        for c in same_dates:
            key = (
                c["distribution_period"],
                c["financial_year_end"],
                c["distribution_number"],
            )
            by_period.setdefault(key, []).append(c)
        for related in by_period.values():
            if len(related) == 1:
                plans.append((related, {"rule": "distinct_official_period"}))
                continue
            roles = {(c["kind"], c["payment_type"]) for c in related}
            records = {c["record_date"] for c in related}
            years = {c["financial_year_end"] for c in related}
            names = set.intersection(
                *(
                    {a["name"] for a in c["attachments"] if a.get("name")}
                    for c in related
                )
            )
            if (
                roles != _SGX_TAX_COMPONENTS
                or len(roles) != len(related)
                or len(records) != 1
                or "" in records
                or len(years) != 1
                or "" in years
                or not names
            ):
                raise _SGXDividendError(
                    "unproven_component_relationship",
                    component_refs=",".join(sorted(c["ref"] for c in related)),
                )
            # Matching metadata only identifies a candidate relationship. It
            # cannot establish that different-URL attachments are identical or
            # that a Choice gross rate excludes the other tax components.
            evidence = verify_notice(related)
            plans.append((related, evidence))
    rows = []
    for members, evidence in plans + [
        ([c], {"rule": "explicit_cancellation"}) for c in cancellations
    ]:
        members = sorted(members, key=lambda c: c["ref"])
        first = members[0]
        cancelled = first["cancelled"]
        refs = [c["ref"] for c in members]
        latest = max(members, key=_sgx_published)
        cash = (
            None
            if cancelled
            else float(sum((c["amount"] for c in members), Fraction()))
        )
        rows.append(
            {
                "code": code,
                "source": SGX_DIVIDEND_SOURCE,
                "status": "已取消" if cancelled else "公开派息计划",
                "ex_date": first["ex_date"] or None,
                "payment_date": first["payment_date"] or None,
                "cash_per_share": cash,
                "currency": first.get("currency"),
                "cancelled": cancelled,
                "plan_id": "sgx:"
                + first["security_identity"]["isin_code"]
                + ":"
                + ",".join(refs),
                "security_identity": deepcopy(first["security_identity"]),
                "component_refs": refs,
                "components": [
                    {k: deepcopy(v) for k, v in c.items() if k != "amount"}
                    for c in members
                ],
                "source_url": latest["source_url"],
                "source_urls": [c["source_url"] for c in members],
                "published_at": latest["published_at"],
                "record_date": first.get("record_date"),
                "distribution_period": first.get("distribution_period"),
                "financial_year_end": first.get("financial_year_end"),
                "merge_evidence": evidence,
            }
        )
    return rows


class DailyDividendEventResolver:
    """Prepare currently actionable stock and fund distributions for one run."""

    def __init__(
        self,
        config: dict,
        *,
        http_get: Callable[..., requests.Response] = requests.get,
    ) -> None:
        self.config = config
        self._http_get = http_get
        self.sgx_dividend_coverage: dict[str, dict] = {}
        settings = config.get("announcements", {}) or {}
        self.timeout = int(settings.get("distribution_timeout_seconds", 10))
        self.user_agent = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/140.0.0.0 Safari/537.36"
        )

    def resolve(
        self,
        announcements: dict[str, list] | None,
        stock_data: pd.DataFrame | None,
        *,
        as_of: date | None = None,
    ) -> list[dict[str, object]]:
        """Return deduplicated pending distributions for visible instruments."""
        report_date = as_of or datetime.now(ZoneInfo("Asia/Shanghai")).date()
        self.sgx_dividend_coverage = {}
        codes = self._codes(stock_data)
        events = self._announcement_events(announcements, report_date)
        events.extend(self._stored_action_events(codes, report_date))

        for code in codes:
            if self._is_mainland_fund(code):
                events.extend(self._mainland_fund_events(code, report_date))
            elif self._is_hk_listed(code):
                events.extend(self._hk_dividend_events(code, report_date))
            elif self._is_sgx_listed(code):
                events.extend(self._sgx_dividend_events(code, report_date))
            elif self._is_overseas_equity_etf(code):
                events.extend(self._yahoo_etf_events(code, report_date))

        selected: dict[tuple[object, ...], dict[str, object]] = {}
        for event in events:
            key = self._event_identity(event)
            existing = selected.get(key)
            if existing is None or self._source_rank(event) < self._source_rank(
                existing
            ):
                selected[key] = event

        return sorted(
            selected.values(),
            key=lambda item: (
                0 if item["status"] == DIVIDEND_EX_UNPAID else 1,
                str(item["ex_date"]),
                str(item["code"]),
            ),
        )

    def public_schedule(
        self,
        announcements: dict[str, list] | None,
        stock_data: pd.DataFrame | None,
        *,
        as_of: date | None = None,
        include_ex_date_only: bool = False,
        before_read: Callable[[], object] | None = None,
    ) -> dict:
        """Read public dates without the pending-report display expiry.

        Coverage describes each source read, not a claim that every distribution
        has been acquired. Missing rows alone never establish cancellation.
        """
        if type(include_ex_date_only) is not bool:
            raise TypeError("include_ex_date_only must be boolean")
        public_options = {"public": True}
        if include_ex_date_only:
            public_options["include_ex_date_only"] = True
        report_date = as_of or datetime.now(ZoneInfo("Asia/Shanghai")).date()
        self.sgx_dividend_coverage = {}
        observed = datetime.now(timezone.utc).isoformat()
        codes = self._codes(stock_data)
        events, coverage = [], []
        # One in-memory public session per schedule, never across polls.
        # Directory and original reads are still scoped to each security.
        sgx = None

        def sgx_provider():
            nonlocal sgx
            if sgx is None:
                sgx = self._sgx_provider(before_read)
            return sgx

        for code in codes:
            sources = [
                (
                    "announcement",
                    lambda c=code: self._announcement_events(
                        {c: (announcements or {}).get(c, [])}, report_date, **public_options
                    ),
                ),
                (
                    "stored_corporate_action",
                    lambda c=code: self._stored_action_events(
                        [c], report_date, **public_options
                    ),
                ),
            ]
            if self._is_mainland_fund(code):
                sources.append(
                    (
                        "fund_distribution",
                        lambda c=code: self._mainland_fund_events(
                            c, report_date, **public_options
                        ),
                    )
                )
            elif self._is_hk_listed(code):
                sources.append(
                    (
                        "hk_dividend_schedule",
                        lambda c=code: self._hk_dividend_events(
                            c, report_date, **public_options
                        ),
                    )
                )
            elif self._is_sgx_listed(code):
                sources.append(
                    (
                        SGX_DIVIDEND_SOURCE,
                        lambda c=code: self._sgx_dividend_events(
                            c, report_date, **public_options, before_read=before_read,
                            provider_factory=sgx_provider,
                        ),
                    )
                )
            elif self._is_overseas_equity_etf(code):
                sources.append(
                    (
                        "yahoo_calendar",
                        lambda c=code: self._yahoo_etf_events(
                            c, report_date, **public_options
                        ),
                    )
                )
            for source, read in sources:
                try:
                    if before_read is not None:
                        before_read()
                    rows = read()
                except Exception as exc:  # noqa: BLE001 - expose source failure as coverage
                    coverage.append(
                        {
                            "code": code,
                            "source": source,
                            "status": "unavailable",
                            "error": type(exc).__name__,
                            "observed_at": observed,
                            **(
                                self.sgx_dividend_coverage.get(
                                    code,
                                    {
                                        "reason": "read_not_started",
                                        "rows": 0,
                                        "complete": False,
                                    },
                                )
                                if source == SGX_DIVIDEND_SOURCE
                                else {}
                            ),
                        }
                    )
                    continue
                gaps = (
                    [
                        "公开派息日缺少除权日，尚无法稳定关联改期；仅可查询，不据此创建到期目标"
                    ]
                    if any(not row.get("ex_date") for row in rows)
                    else []
                )
                coverage.append(
                    {
                        "code": code,
                        "source": source,
                        "status": "partial" if gaps else "available",
                        "observed_at": observed,
                        "rows": len(rows),
                        "gaps": gaps,
                        **(
                            self.sgx_dividend_coverage.get(code, {})
                            if source == SGX_DIVIDEND_SOURCE
                            else {}
                        ),
                    }
                )
                for row in rows:
                    urls = {
                        "fund_distribution": FUND_DISTRIBUTION_URL.format(code=code),
                        "hk_dividend_schedule": ETNET_HK_DIVIDEND_URL.format(
                            code=code.lstrip("0") or "0"
                        ),
                        "yahoo_calendar": YAHOO_QUOTE_URL.format(ticker=code),
                    }
                    events.append(
                        {
                            **row,
                            "observed_at": row.get("observed_at") or observed,
                            "source_url": row.get("source_url") or urls.get(source, ""),
                            "trigger_available": bool(row.get("ex_date")),
                        }
                    )
        return {
            "as_of": report_date.isoformat(),
            "events": events,
            "coverage": coverage,
            "monitored_symbols": codes,
            "observed_at": observed,
            "status": "partial"
            if any(c["status"] != "available" for c in coverage)
            else "available",
            "coverage_note": "仅已采集、显式公开的日期；并非全市场完整性证明",
        }

    @staticmethod
    def pending_events(schedule: dict) -> list[dict]:
        """Apply only the existing report display lifetime to public rows."""
        as_of = (
            _as_date(schedule.get("as_of"))
            or datetime.now(ZoneInfo("Asia/Shanghai")).date()
        )
        selected = {}
        cancelled_refs = {
            (
                row.get("code"),
                (row.get("security_identity") or {}).get("isin_code"),
                ref,
            )
            for row in schedule.get("events", [])
            if row.get("cancelled")
            for ref in row.get("component_refs", [])
        }
        for row in schedule.get("events", []):
            if row.get("cancelled"):
                continue
            if any(
                (
                    row.get("code"),
                    (row.get("security_identity") or {}).get("isin_code"),
                    ref,
                )
                in cancelled_refs
                for ref in row.get("component_refs", [])
            ):
                continue
            status = _event_status(
                _as_date(row.get("ex_date")), _as_date(row.get("payment_date")), as_of
            )
            if status is None:
                continue
            event = {
                key: row.get(key)
                for key in (
                    "code",
                    "ex_date",
                    "payment_date",
                    "cash_per_share",
                    "currency",
                    "source",
                )
            }
            event["status"] = status
            if row.get("source") == "hk_dividend_schedule" and "cash_parse" in row:
                event["cash_parse"] = row["cash_parse"]
            if row.get("source") == SGX_DIVIDEND_SOURCE:
                for name in _SGX_EVENT_METADATA:
                    if name in row:
                        event[name] = deepcopy(row[name])
            key = DailyDividendEventResolver._event_identity(event)
            old = selected.get(key)
            if old is None or DailyDividendEventResolver._source_rank(
                event
            ) < DailyDividendEventResolver._source_rank(old):
                selected[key] = event
        return sorted(
            selected.values(),
            key=lambda row: (
                0 if row["status"] == DIVIDEND_EX_UNPAID else 1,
                str(row["ex_date"]),
                str(row["code"]),
            ),
        )

    @staticmethod
    def _codes(stock_data: pd.DataFrame | None) -> list[str]:
        if stock_data is None or "stock_code" not in stock_data:
            return []
        return list(
            dict.fromkeys(
                str(code).strip().upper()
                for code in stock_data["stock_code"].tolist()
                if str(code).strip()
            )
        )

    @staticmethod
    def _event_identity(event: dict) -> tuple:
        key = tuple(
            event.get(name)
            for name in (
                "code",
                "ex_date",
                "payment_date",
                "cash_per_share",
                "currency",
            )
        )
        # Equal amounts/dates do not establish equal SGX corporate actions.
        # Unlinked historical sources keep their own identity rather than
        # overriding official component evidence by the old source ranking.
        if DailyDividendEventResolver._is_sgx_listed(str(event.get("code", ""))):
            return (*key, event.get("plan_id") or event.get("source"))
        return key

    @staticmethod
    def _source_rank(event: dict[str, object]) -> int:
        source = str(event.get("source", ""))
        return {
            "announcement": 0,
            "fund_distribution": 1,
            "hk_dividend_schedule": 1,
            SGX_DIVIDEND_SOURCE: 1,
            "stored_corporate_action": 2,
            "yahoo_calendar": 3,
        }.get(source, 9)

    @staticmethod
    def _event(
        *,
        code: str,
        ex_date: date | None,
        payment_date: date | None,
        cash_per_share: float | None,
        status: str,
        source: str,
        currency: str | None = None,
    ) -> dict[str, object]:
        return {
            "code": code,
            "ex_date": ex_date.isoformat() if ex_date else None,
            "payment_date": payment_date.isoformat() if payment_date else None,
            "cash_per_share": cash_per_share,
            "currency": currency,
            "status": status,
            "source": source,
        }

    def _announcement_events(
        self, announcements: dict[str, list] | None, as_of: date, *,
        public=False, include_ex_date_only=False
    ) -> list[dict[str, object]]:
        events: list[dict[str, object]] = []
        for raw_code, items in (announcements or {}).items():
            code = str(raw_code).strip().upper()
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                dividend = item.get("llm_extracted_dividend") or {}
                if not isinstance(dividend, dict) or not dividend.get("success"):
                    continue
                cash = _finite_positive(dividend.get("cash_dividend_per_share"))
                ex_date = _as_date(dividend.get("ex_rights_date"))
                payment_date = _as_date(dividend.get("payment_date"))
                status = _event_status(
                    ex_date, payment_date, as_of, public=public,
                    include_ex_date_only=include_ex_date_only,
                )
                if status is None or (ex_date is None and not public):
                    continue
                events.append(
                    self._event(
                        code=code,
                        ex_date=ex_date,
                        payment_date=payment_date,
                        cash_per_share=cash,
                        currency=None,
                        status=status,
                        source="announcement",
                    )
                )
                if public:
                    events[-1].update(
                        source_url=str(
                            item.get("url", item.get("announcement_url", ""))
                        ),
                        published_at=str(
                            item.get("published_at", item.get("date", ""))
                        ),
                        cancelled=dividend.get("cancelled") is True,
                    )
        return events

    def _stored_action_events(
        self, codes: Iterable[str], as_of: date, *,
        public=False, include_ex_date_only=False
    ) -> list[dict[str, object]]:
        """Use dated local actions when the upstream source supplied payable dates."""
        try:
            from .market_history import PointInTimeMarketStore

            settings = self.config.get("point_in_time_data", {}) or {}
            store = PointInTimeMarketStore(
                settings.get("output_dir", "data/point_in_time")
            )
        except Exception as exc:  # pragma: no cover - optional report enrichment
            if public:
                raise
            logger.debug("日报公司行为存储不可用: %s", exc)
            return []

        events = []
        for code in codes:
            try:
                bundle = store.read(code, config=self.config)
            except Exception as exc:
                if public:
                    raise
                logger.debug("读取 %s 的日报公司行为失败: %s", code, exc)
                continue
            if bundle is None:
                continue
            for action in bundle.actions:
                cash = _finite_positive(action.cash_per_share)
                status = _event_status(
                    action.ex_date, action.payable_date, as_of, public=public,
                    include_ex_date_only=include_ex_date_only,
                )
                if status is None or (cash is None and not public):
                    continue
                events.append(
                    self._event(
                        code=code,
                        ex_date=action.ex_date,
                        payment_date=action.payable_date,
                        cash_per_share=cash,
                        currency=getattr(action, "currency", None),
                        status=status,
                        source="stored_corporate_action",
                    )
                )
        return events

    @staticmethod
    def _is_mainland_fund(code: str) -> bool:
        return code.isdigit() and len(code) == 6 and (is_etf(code) or is_reit(code))

    @staticmethod
    def _is_hk_listed(code: str) -> bool:
        return code.isdigit() and len(code) == 5

    @staticmethod
    def _is_sgx_listed(code: str) -> bool:
        return code.endswith((".SI", "-SI")) or code.startswith("SG:")

    def _sgx_provider(self, before_read: Callable | None = None):
        from .sgx_disclosures import SGXDisclosureProvider

        provider = SGXDisclosureProvider(self.config)
        if before_read is not None:

            def check_budget():
                remaining = before_read()
                if type(remaining) in {int, float}:
                    provider.deadline = min(
                        provider.deadline, time.monotonic() + remaining
                    )
                return False

            # Provider and AuthorityHTTP invoke this before requests and while
            # waiting for admission, including fetch pagination and detail reads.
            provider.cancelled = check_budget
        return provider

    @staticmethod
    def _sgx_verify_notice(provider, members, diagnostic, before_read=None):
        """Read only a candidate group's linked official PDFs via shared storage.

        Different URLs must be retrieved/hashed to establish byte identity;
        identical content is parsed once through DataHub's SHA-keyed cache.
        No new HTTP client, general body crawler or LLM is involved.
        """
        from .sgx_disclosures import official_url

        evidence = {
            "rule": "same_period_complementary_tax_components",
            "component_refs": sorted(m["ref"] for m in members),
            "pdf_content_verified_at_runtime": False,
            "attachments": [],
        }
        diagnostic.setdefault("attachment_evidence", []).append(evidence)
        try:
            urls = {}
            for member in members:
                if not member["attachments"]:
                    raise _SGXDividendError("attachment_missing")
                for attachment in member["attachments"]:
                    url = official_url(attachment["url"])
                    urls.setdefault(url, set()).add(member["ref"])
            originals = []
            for url, refs in sorted(urls.items()):
                if before_read is not None:
                    before_read()
                metadata = {"redirect_urls": []}

                def download(_target, url=url, metadata=metadata):
                    visited = set()
                    while True:
                        url = official_url(url)
                        if url in visited:
                            raise _SGXDividendError("attachment_redirect_loop")
                        visited.add(url)
                        response = provider._get(url)
                        if response.status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location")
                            if not location:
                                raise _SGXDividendError("attachment_redirect_missing")
                            url = official_url(urljoin(url, location))
                            metadata["redirect_urls"].append(url)
                            continue
                        if response.status_code != 200:
                            raise _SGXDividendError("attachment_read_failed")
                        metadata["final_url"] = url
                        return response.content

                # A new official version must not silently reuse an older
                # attachment under a URL that the publisher has reused.
                version = json.dumps(
                    sorted((m["ref"], m["published_at"]) for m in members),
                    separators=(",", ":"),
                )
                original = provider.hub.ensure_original(
                    url,
                    download,
                    version=version,
                    content_type="application/pdf",
                    source_metadata=metadata,
                )
                originals.append(original)
                stored = original.get("source_metadata", {})
                evidence["attachments"].append(
                    {
                        "url": url,
                        "sha256": original["sha256"],
                        "component_refs": sorted(refs),
                        "final_url": stored.get("final_url", url),
                        "redirect_urls": stored.get("redirect_urls", []),
                    }
                )
            if len({o["sha256"] for o in originals}) != 1:
                raise _SGXDividendError("attachment_content_conflict")
            if before_read is not None:
                before_read()
            parsed = provider.hub.ensure_parsed(originals[0]["path"], "application/pdf")
            if (
                not parsed.get("complete")
                or not parsed.get("content")
                or parsed.get("images")
            ):
                raise _SGXDividendError("attachment_text_unavailable")
            text = "\n".join(
                block["text"]
                for block in parsed["content"]
                if block.get("type") == "text" and block.get("text")
            )
            evidence["proof"] = _sgx_notice_proof(text, members)
            evidence["pdf_content_verified_at_runtime"] = True
            return deepcopy(evidence)
        except Exception as exc:
            reason = (
                exc.reason
                if isinstance(exc, _SGXDividendError)
                else "attachment_read_failed"
            )
            evidence["reason"] = reason
            raise _SGXDividendError(
                reason, component_refs=",".join(evidence["component_refs"])
            ) from exc

    def _sgx_dividend_events(
        self,
        code: str,
        as_of: date,
        *,
        public=False,
        include_ex_date_only=False,
        before_read: Callable | None = None,
        provider_factory: Callable | None = None,
    ) -> list[dict]:
        from .sgx_disclosures import official_url, security_code

        diagnostic = {
            "status": "unavailable",
            "complete": False,
            "rows": 0,
            "coverage_end": as_of.isoformat(),
            "gaps": [],
        }
        self.sgx_dividend_coverage[code] = diagnostic
        current = {}
        try:
            # Reuse the acquisition window; the report display window does not
            # constrain still-unpaid corporate actions. 420 is the existing
            # announcements.dividend_days default, not a new display gate.
            days = (self.config.get("announcements", {}) or {}).get(
                "dividend_days", 420
            )
            if type(days) is not int or days < 0:
                raise _SGXDividendError("invalid_acquisition_window")
            start = as_of - timedelta(days=days)
            diagnostic["coverage_start"] = start.isoformat()
            provider = (
                provider_factory() if provider_factory else self._sgx_provider(before_read)
            )
            items = provider.fetch(code, start, as_of)
            diagnostic["source_count"] = len(items)
            candidates = [
                item
                for item in items
                if _SGX_DIVIDEND_TITLE.search(
                    " ".join(
                        str(item.get(key, "")) for key in ("title", "type", "category")
                    )
                )
            ]
            diagnostic["candidate_count"] = len(candidates)
            versions: dict[tuple, list[dict]] = {}
            symbol = security_code(code)
            for current in candidates:
                if before_read is not None:
                    before_read()
                detail = provider.detail(current)
                identity = detail.get("security_identity", {})
                if identity.get("stock_code") != symbol or not identity.get(
                    "isin_code"
                ):
                    raise _SGXDividendError("security_identity_mismatch")
                official_url(detail["url"])
                published = _sgx_published(detail)
                if (
                    not start
                    <= published.astimezone(ZoneInfo("Asia/Singapore")).date()
                    <= as_of
                ):
                    raise _SGXDividendError("publication_outside_window")
                ref = _sgx_field(detail["fields"], "corporate action reference")
                key = (identity["isin_code"], ref)
                versions.setdefault(key, []).append(detail)
            selected = []
            for entries in versions.values():
                newest = max(_sgx_published(entry) for entry in entries)
                latest = [entry for entry in entries if _sgx_published(entry) == newest]
                current = latest[0]
                # Same timestamp is not resolved with document ID or fetch order.
                if any(entry["fields"] != current["fields"] for entry in latest[1:]):
                    raise _SGXDividendError("conflicting_versions")
                # Identical duplicated latest records may share content but have
                # different official documents; preserve every source, never pick
                # one arbitrarily and lose the others.
                if any(entry["url"] != current["url"] for entry in latest[1:]):
                    raise _SGXDividendError("ambiguous_version_documents")
                selected.append(_sgx_component(
                    current, include_ex_date_only=include_ex_date_only,
                ))
            rows = _sgx_distribution_rows(
                code,
                selected,
                lambda members: self._sgx_verify_notice(
                    provider, members, diagnostic, before_read
                ),
            )
            diagnostic.update(
                status="available",
                complete=True,
                rows=len(rows),
                active_rows=sum(not row["cancelled"] for row in rows),
                component_count=len(selected),
                superseded_count=len(candidates) - len(selected),
                cancelled_refs=sorted(c["ref"] for c in selected if c["cancelled"]),
                reason="no_matching_announcements" if not candidates else "parsed",
            )
            if public:
                return rows
            return self.pending_events({"as_of": as_of.isoformat(), "events": rows})
        except Exception as exc:  # Atomically fail this symbol/source.
            reason = (
                exc.reason
                if isinstance(exc, _SGXDividendError)
                else "source_read_failed"
            )
            gap = {"reason": reason, "error_type": type(exc).__name__}
            if isinstance(exc, _SGXDividendError):
                gap.update(exc.context)
            if current.get("url") and "component_refs" not in gap:
                gap["source_url"] = current["url"]
            diagnostic.update(
                status="unavailable",
                complete=False,
                rows=0,
                active_rows=0,
                reason=reason,
                gaps=[gap],
                error=type(exc).__name__,
            )
            if public:
                raise
            logger.warning("SGX %s 分配来源不可用: %s", code, reason)
            return []

    @staticmethod
    def _is_overseas_equity_etf(code: str) -> bool:
        reference = ETF_VALUATION_REFERENCES.get(code)
        return reference is not None and reference.kind in {
            "vanguard_sp500",
            "yahoo_fund",
        }

    def _get(self, url: str, **kwargs: object) -> requests.Response:
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.setdefault("User-Agent", self.user_agent)
        headers.setdefault(
            "Accept",
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8",
        )
        headers.setdefault("Accept-Language", "en-US,en;q=0.9")
        response = self._http_get(url, headers=headers, timeout=self.timeout, **kwargs)
        response.raise_for_status()
        return response

    def confirms_fund_ex_cash(
        self, code: str, today: date, close: float, reference: float
    ) -> bool:
        """Require an exact cash reconciliation, never a price tolerance."""
        from decimal import Decimal

        if not self._is_mainland_fund(code) or close <= reference:
            return False
        matches = [
            item for item in self._mainland_fund_events(code, today, public=True)
            if item["ex_date"] == today.isoformat() and item["currency"] == "CNY"
        ]
        if len(matches) != 1 or not matches[0]["cash_per_share"]:
            return False
        return Decimal(str(close)) - Decimal(str(reference)) == Decimal(
            str(matches[0]["cash_per_share"])
        )

    def _mainland_fund_events(
        self, code: str, as_of: date, *, public=False, include_ex_date_only=False
    ) -> list[dict[str, object]]:
        """Read explicit ex-date and payment-date fields from a fund record."""
        try:
            html = self._get(FUND_DISTRIBUTION_URL.format(code=code)).text
            soup = BeautifulSoup(html, "html.parser")
        except Exception as exc:
            if public:
                raise
            logger.info("ETF %s 分红表暂不可用: %s", code, exc)
            return []

        events = []
        recognized = False
        for table in soup.find_all("table"):
            headers = [cell.get_text(" ", strip=True) for cell in table.select("th")]
            if not {"除息日", "分红发放日"}.issubset(headers):
                continue
            recognized = True
            for row in table.select("tr"):
                cells = [cell.get_text(" ", strip=True) for cell in row.select("td")]
                if len(cells) < 5:
                    continue
                ex_date = _as_date(cells[2])
                payment_date = _as_date(cells[4])
                status = _event_status(
                    ex_date, payment_date, as_of, public=public,
                    include_ex_date_only=include_ex_date_only,
                )
                if status is None or (ex_date is None and not public):
                    continue
                amount_match = re.search(r"现金\s*([0-9]+(?:\.[0-9]+)?)", cells[3])
                per_ten = _finite_positive(
                    amount_match.group(1) if amount_match else None
                )
                events.append(
                    self._event(
                        code=code,
                        ex_date=ex_date,
                        payment_date=payment_date,
                        cash_per_share=per_ten / 10.0 if per_ten is not None else None,
                        currency="CNY",
                        status=status,
                        source="fund_distribution",
                    )
                )
        if public and not recognized:
            raise ValueError("fund distribution table unavailable")
        return events

    def _hk_dividend_events(
        self, code: str, as_of: date, *, public=False, include_ex_date_only=False
    ) -> list[dict[str, object]]:
        """Read dated HK distribution schedules, independent of LLM extraction."""
        try:
            html = self._get(
                ETNET_HK_DIVIDEND_URL.format(code=code.lstrip("0") or "0")
            ).text
            soup = BeautifulSoup(html, "html.parser")
        except Exception as exc:
            if public:
                raise
            logger.info("港股 %s 分红日历暂不可用: %s", code, exc)
            return []

        events = []
        recognized = False
        for table in soup.find_all("table"):
            rows = table.find_all("tr")
            if not rows:
                continue
            headers = [
                cell.get_text(" ", strip=True) for cell in rows[0].find_all("td")
            ]
            if not {"事項", "除淨日", "派送日"}.issubset(headers):
                continue
            recognized = True
            event_index = headers.index("事項")
            ex_index = headers.index("除淨日")
            payment_index = headers.index("派送日")
            for row in rows[1:]:
                cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td")]
                if len(cells) <= max(event_index, ex_index, payment_index):
                    continue
                ex_date = _as_date(cells[ex_index])
                payment_date = _as_date(cells[payment_index])
                status = _event_status(
                    ex_date, payment_date, as_of, public=public,
                    include_ex_date_only=include_ex_date_only,
                )
                if status is None or (ex_date is None and not public):
                    continue
                parsed_cash = _hk_cash_description(cells[event_index])
                if parsed_cash is None:
                    continue
                events.append(
                    self._event(
                        code=code,
                        ex_date=ex_date,
                        payment_date=payment_date,
                        cash_per_share=parsed_cash["cash_per_share"],
                        currency=parsed_cash["currency"],
                        status=status,
                        source="hk_dividend_schedule",
                    )
                )
                events[-1]["cash_parse"] = parsed_cash["cash_parse"]
                if public:
                    publication_index = (
                        headers.index("公布日期") if "公布日期" in headers else None
                    )
                    publication = (
                        _as_date(cells[publication_index])
                        if publication_index is not None
                        else None
                    )
                    events[-1]["published_at"] = (
                        publication.isoformat() if publication else ""
                    )
        if public and not recognized:
            raise ValueError("HK dividend table unavailable")
        return events

    def _yahoo_etf_events(
        self, code: str, as_of: date, *, public=False, include_ex_date_only=False
    ) -> list[dict[str, object]]:
        """Read explicit calendar dates; lifecycle may opt into ex-date-only rows."""
        try:
            result = self._yahoo_quote_summary(code)
            calendar = result.get("calendarEvents", {})
            ex_date = self._yahoo_date(calendar.get("exDividendDate"))
            payment_date = self._yahoo_date(calendar.get("dividendDate"))
            status = _event_status(
                ex_date,
                payment_date,
                as_of,
                public=public,
                include_ex_date_only=include_ex_date_only,
            )
            if status is None or (ex_date is None and not public):
                return []
            return [
                self._event(
                    code=code,
                    ex_date=ex_date,
                    payment_date=payment_date,
                    cash_per_share=(
                        self._yahoo_dividend_amount(code, ex_date, as_of)
                        if ex_date
                        else None
                    ),
                    currency=None,
                    status=status,
                    source="yahoo_calendar",
                )
            ]
        except Exception as exc:
            if public:
                raise
            logger.info("海外 ETF %s 分红日历暂不可用: %s", code, exc)
            return []

    def _yahoo_quote_summary(self, code: str) -> dict[str, Any]:
        page = self._get(YAHOO_QUOTE_URL.format(ticker=code)).text
        # Yahoo's Svelte page stores the response JSON as an escaped string in
        # an application/json script.  Parse the raw script body: BeautifulSoup
        # can discard or rewrite this payload before its two JSON layers decode.
        for match in re.finditer(
            r'<script\b[^>]*\btype=["\']application/json["\'][^>]*>'
            r"(.*?)</script>",
            page,
            flags=re.IGNORECASE | re.DOTALL,
        ):
            try:
                outer = json.loads(html_lib.unescape(match.group(1)))
                body = outer.get("body") if isinstance(outer, dict) else None
                if not isinstance(body, str):
                    continue
                result = json.loads(body).get("quoteSummary", {}).get("result", [])
                if result and "calendarEvents" in result[0]:
                    return result[0]
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        raise ValueError("Yahoo 未返回 ETF 分红日历")

    @staticmethod
    def _yahoo_date(value: object) -> date | None:
        if isinstance(value, dict):
            raw = value.get("raw")
            if raw is not None:
                try:
                    return datetime.fromtimestamp(float(raw), tz=timezone.utc).date()
                except (TypeError, ValueError, OSError, OverflowError):
                    return None
            value = value.get("fmt")
        if isinstance(value, (int, float)):
            try:
                return datetime.fromtimestamp(float(value), tz=timezone.utc).date()
            except (TypeError, ValueError, OSError, OverflowError):
                return None
        return _as_date(value)

    def _yahoo_dividend_amount(
        self, code: str, ex_date: date, as_of: date
    ) -> float | None:
        """A past ex-date has an explicit distribution amount in chart events."""
        if ex_date > as_of:
            return None
        try:
            end = (
                int(
                    datetime.combine(as_of, datetime.min.time())
                    .replace(tzinfo=timezone.utc)
                    .timestamp()
                )
                + 86_400
            )
            start = end - int(timedelta(days=367).total_seconds())
            payload = self._get(
                YAHOO_CHART_URL.format(ticker=code),
                params={
                    "period1": start,
                    "period2": end,
                    "interval": "1d",
                    "events": "div,splits",
                },
            ).json()
            dividends = (
                payload.get("chart", {})
                .get("result", [{}])[0]
                .get("events", {})
                .get("dividends", {})
            )
            for item in dividends.values():
                if self._yahoo_date(item.get("date")) == ex_date:
                    return _finite_positive(item.get("amount"))
        except Exception as exc:  # noqa: BLE001 - optional source enrichment
            logger.debug("Yahoo %s 分红金额暂不可用: %s", code, exc)
        return None
