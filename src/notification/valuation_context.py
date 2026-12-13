"""Render frozen valuation hits from the report worker's verified binding."""

from __future__ import annotations

import html
import re
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal

from zoneinfo import ZoneInfo

_SCENARIOS = {"low": "悲观", "base": "基准", "high": "乐观"}


def _source_time(stamp: str, market: str | None) -> str:
    observed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if observed.tzinfo is None:
        raise ValueError("valuation hit lacks a source timezone")
    beijing = observed.astimezone(ZoneInfo("Asia/Shanghai"))
    text = f"北京时间 {beijing.isoformat()}"
    if market == "US":
        local = observed.astimezone(ZoneInfo("America/New_York"))
        text = f"美东时间 {local.isoformat()} · {text}"
    return text


def valuation_summary(config: Mapping) -> str:
    """Use event prices and clocks, never the later report quote or Pi's reason."""
    binding = config.get("_trigger_context")
    if not isinstance(binding, Mapping) or not binding.get("valuation_hits"):
        return ""
    lines = ["估值价格线命中"]
    for hit in binding["valuation_hits"]:
        rule = hit["rule_ref"]
        stock = hit["identity"]
        observed = hit["observed"]
        condition = hit["condition"]
        scenario = _SCENARIOS[condition["scenario"]]
        rate = Decimal(str(condition["hurdle"])) * 100
        currency = condition["currency"]
        stamp = _source_time(observed["observed_at"], stock.get("market"))
        # Newlines from the producer must not masquerade as another rule.
        name = " ".join(stock["name"].split())
        basis = " ".join(hit["model_basis"].split())
        # Preserve both prices exactly, including a boundary hit at full precision.
        line = (
            f"规则 #{rule['number']} · {name} {stock['symbol']} · "
            f"{scenario} · 要求年回报率 {rate.normalize():f}%\n"
            f"命中价 {observed['last']} {currency} ≤ "
            f"阈值 {condition['value']} {currency} · {stamp}\n"
            f"估值依据 {basis} · "
            f"快照报价日 {hit['snapshot_ref']['quote_as_of']}"
        )
        lines.append(line)
    return "\n\n".join(lines)


def valuation_html(config: Mapping) -> str:
    text = valuation_summary(config)
    if not text:
        return ""
    title, *hits = text.split("\n\n")
    paragraphs = "".join(
        '<p style="margin:8px 0 0;">' + html.escape(hit).replace("\n", "<br>") + "</p>"
        for hit in hits
    )
    return (
        '<section class="valuation-hits" style="max-width:680px;margin:12px auto;'
        "box-sizing:border-box;padding:14px 16px;border-radius:8px;"
        "background:#173b62;color:#fff;font-size:13px;line-height:1.6;"
        'overflow-wrap:anywhere;">'
        f"<strong>{html.escape(title)}</strong>{paragraphs}</section>"
    )


def valuation_markdown(config: Mapping) -> str:
    """Feishu markdown must not interpret an issuer name as a link or mention."""
    return re.sub(r"([\\`*_{}\[\]()<>#!~|])", r"\\\1", valuation_summary(config))
