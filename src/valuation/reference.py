"""XBorder reference/1. A rate identifies one published row only."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from zoneinfo import ZoneInfo

from ..data.market_calendar import resolve_market_data_cutoff
from . import Rejected
from .profiles import digest

SCHEMA = "xborder.reference/1"
_SCHEMA = json.loads(
    (
        Path(__file__).parents[2] / "docs/design/xborder_reference_v1.schema.json"
    ).read_bytes()
)
if (
    digest(_SCHEMA)
    != "f57de000a7cfb413667e85e4e48c72fe9a679fe6b7db13d4f2c5c45147e527a2"
):
    raise RuntimeError("XBorder reference schema digest mismatch")
VALIDATOR = Draft202012Validator(_SCHEMA, format_checker=FormatChecker())

# P7, 2026-12-13: the R15 BRK-B export's descending discount grid.
# Reject drift until the producer contract is reviewed. Never compute a price.
RATES = {"low": 0.09, "base": 0.07, "high": 0.05}
LABELS = {"low": "悲观", "base": "基准", "high": "乐观"}
NOTICE = "B 级参考估值、非完整内在价值"
RATE_GUIDE = "、".join(f"{LABELS[k]}={v:.0%}" for k, v in RATES.items())
CLARIFY = (
    f"{NOTICE}。折现率为{RATE_GUIDE}。不支持同一回报率下的多档估值，"
    "如坚持两档均用 7%，需要其他模型。是否按各档原折现率继续？"
)


def check_reference_request(
    text: str, scenarios: list[str], *, preview: bool = False
) -> None:
    """Do not let a tool call quietly drop a conflicting rate from the turn."""

    rates = re.findall(r"(\d+(?:\.\d+)?)\s*[%％]", text)
    names = {v: k for k, v in LABELS.items()}
    named = [
        names.get(word, word)
        for word in re.findall(r"悲观|基准|乐观|\b(?:low|base|high)\b", text.lower())
    ]
    multiple = re.search(r"两档|两种情景|两个情景|三档|都用|均按|统一", text)
    if multiple and len(rates) == 1 and re.search("坚持|必须|一定要", text):
        raise Rejected(
            "reference_rate_unsupported",
            message=f"{NOTICE}。{RATE_GUIDE}。不支持多档使用同一折现率，需要其他模型。",
        )
    if (
        (preview and named and set(named) != set(scenarios))
        or (multiple and len(rates) == 1)
        or (
            rates
            and [Decimal(v) for v in rates]
            != [Decimal(str(RATES[k])) * 100 for k in (named or scenarios)]
        )
    ):
        raise Rejected("reference_rate_mismatch", message=CLARIFY)


def verify(env: dict, raw: dict, markdown: str, now: datetime) -> None:
    """Cross-check standalone reference-report-1 evidence, without a stock bundle."""
    q, original = env["quality"], raw["quality"]
    target, inputs = raw["target"], raw["inputs"]
    if not (
        env["symbol"] == raw["code"] == target["company"] == "BRK-B"
        and env["name"] == target["name"]
        and env["unit"] == raw["unit"] == "USD/股"
        and env["currency"]
        == target["price_currency"]
        == target["financial_currency"]
        == "USD"
        and env["source"] == raw["schema_version"] == "reference-report-1"
        and env["reference_policy"] == original["policy"]
        and env["as_of"] == q["as_of"] == raw["as_of"]
        and env["price"] is not None
        and env["price"] == target["current_price"] == inputs["quote"]
        and env["quote_as_of"] == target["current_price_date"] == inputs["quote_date"]
        and q["selected_route"] == raw["valuation_basis"] == "group_shareholder_return"
        and original["status"] == raw["status"] == "reference"
        and original["reference"] is True
        and original["missing"] == []
        and not raw.get("profile_audit")
        and raw["valuations"] == {}
        and all(original[k] == v for k, v in q.items() if k != "sources")
        and q["sources"]
        == [
            dict(s, origin=f"quality.sources/{i}")
            for i, s in enumerate(original["sources"])
        ]
    ):
        raise Rejected("invalid_package")
    day = date.fromisoformat(env["as_of"])
    cutoff = resolve_market_data_cutoff(env["symbol"], date.max, as_of=now)
    cover = inputs["cover"]
    quote_url = "https://query1.finance.yahoo.com/v8/finance/chart/BRK-B"
    close = inputs.get("us_close")
    if close:
        from ..ah_quotes import KLINE

        quote_url = KLINE
        if not (
            close["code"] == "usBRK.B.N"
            and close["day"] == env["quote_as_of"]
            and close["price"] == env["price"]
            and close["directory"] == cover["url"]
            and any("BRK.B.N" in text for text in q["limitations"])
        ):
            raise Rejected("identity_mismatch")
    fixed = cover["status"] == "fixed_reference"
    if fixed and not (
        cover["current_shares"] is None
        and cover["fixed_observation"] == inputs["fixed_shares"] > 0
        and cover["age_days"] > cover["max_age_days"]
        and cover["disclosure"] in q["limitations"]
        and cover["record_period"] in cover["disclosure"]
        and not cover["submissions"]["stale"]
        and not cover["submissions"]["refresh_failed"]
    ):
        raise Rejected("invalid_package")
    if not (
        cutoff.effective_end.isoformat() == env["quote_as_of"] <= env["as_of"]
        and day <= now.astimezone(ZoneInfo("Asia/Shanghai")).date()
        and cover["quote_date"] == env["quote_as_of"]
        and (fixed or cover["status"] == "ok")
        and all(
            evidence["stale"] is False and evidence["refresh_failed"] is False
            for evidence in (cover, cover["companyfacts"])
        )
    ):
        raise Rejected("stale_source")
    evidence = set()
    for source in q["sources"]:
        stamp = source["source_date"]
        if not (
            source["sha256"]
            and source["observed"]
            and source["observed"] <= stamp[:10] <= env["as_of"]
            and (
                len(stamp) == 10
                or datetime.fromisoformat(stamp.replace("Z", "+00:00")) <= now
            )
            and source["sha256"] in markdown
            and source["url"] in markdown
        ):
            raise Rejected("stale_source")
        evidence.add((source["url"], source["sha256"], source["observed"]))
    annual = inputs["annual"]
    facts = cover["companyfacts"]
    if not (
        {
            (cover["url"], cover["sha256"], cover["record_period"]),
            (facts["source"], facts["sha256"], annual["period"]),
            (annual["url"], annual["sha256"], annual["period"]),
        }
        <= evidence
        and any(
            s["observed"] == env["quote_as_of"] and s["url"] == quote_url
            for s in q["sources"]
        )
    ):
        raise Rejected("stale_source")
    sections = {
        line[3:]: i
        for i, line in enumerate(markdown.splitlines(), 1)
        if line.startswith("## ")
    }
    if (
        sections != env["artifacts"]["markdown"]["sections"]
        or not all(
            text in markdown
            for text in (
                "BRK.B",
                "覆盖评级 B",
                "reference=true",
                env["reference_policy"],
                q["reference_basis"],
                *q["limitations"],
                *q["reject_if"],
            )
        )
        or raw["scenarios"].keys() != RATES.keys()
    ):
        raise Rejected("invalid_package")
    previous = 0
    for key, rate in RATES.items():
        row = env["scenarios"][key]
        src = raw["scenarios"][key]
        if not (
            row["basis"] == q["selected_route"]
            and row["rate"] == src["rate"] == rate
            and row["price"] == src["price"] > previous
            and f"折现率 {rate:.2%} · 参考值 {row['price']:.6f} {env['unit']}"
            in markdown
        ):
            raise Rejected(
                "invalid_package", message=f"参考原件与三档不符，预期{RATE_GUIDE}。"
            )
        previous = row["price"]


def disclosure(quality: dict) -> str:
    limits = " ".join(quality["limitations"])
    reject = "、".join(quality["reject_if"])
    return (
        f"{NOTICE}。限制 {' '.join(limits.split())} 拒算条件 {' '.join(reject.split())}"
    )


def report_view(key: str, snapshot: dict) -> dict:
    q = snapshot["quality"]
    rows = [
        f"{label} · 折现率 {row['rate']:.0%} · {row['price']:.6f} {snapshot['unit']}"
        for k, label in LABELS.items()
        if (row := snapshot["scenarios"][k])
    ]
    summary = "\n".join(
        [
            f"{snapshot['identity']['symbol']} · {NOTICE}",
            f"{snapshot['reference_policy']} · {q['reference_basis']}",
            f"报价 {snapshot['price']} {snapshot['unit']}（{snapshot['quote_as_of']}）",
            *rows,
            snapshot["meaning"],
            disclosure(q),
        ]
    )
    return dict(snapshot, report_id=key, template_version=SCHEMA, summary=summary)
