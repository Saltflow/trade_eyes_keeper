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


def _oil_lines(hit: dict) -> str:
    obs, condition = hit["observed"], hit["condition"]
    series = obs["series"]
    lines = [
        (
            f"规则 #{hit['rule_ref']['number']} · 00883 中国海油 · "
            f"{series['benchmark']} {series['symbol']} {obs['last']} ≤ {condition['value']} USD/bbl"
        ),
        f"{series['provider']} · 报价 {_source_time(obs['source_time'], 'US')}",
        f"命中 {_source_time(hit['matched_at'], None)} · {hit['model_basis']}",
    ]
    if hit.get("failure"):
        lines.append(f"估值失败（{hit['failure']}），本次命中已消费，不自动重算。")
    else:
        ref = hit["snapshot_ref"]
        lines.append(
            f"估值 {_source_time(ref['published_at'], None)} · 股票报价日 {ref['quote_as_of']}"
            f" · HKD/股（要求年回报率）"
        )
        for key, label in _SCENARIOS.items():
            values = hit["scenarios"].get(key, {})
            prices = "，".join(
                f"{(Decimal(rate) * 100).normalize():f}% {format(price, '.4f') if price is not None else '—'}"
                for rate, price in values.items()
            )
            path = hit["realized_prices"].get(key, [])
            realized = " / ".join(
                dict.fromkeys(f"{v:g}" for v in path if type(v) in (float, int))
            )
            lines.append(
                f"{label} · 实现油价 {realized or '—'} USD/bbl · {prices or '缺失'}"
            )
        lines.append(f"快照 {ref['snapshot_id']}")
    if hit.get("gaps"):
        lines.append("缺口 " + "、".join(" ".join(g.split()) for g in hit["gaps"]))
    return "\n".join(lines)


def has_option_hits(config: Mapping) -> bool:
    binding = config.get("_trigger_context")
    return isinstance(binding, Mapping) and any(
        "option_summary" in hit["observed"]
        for hit in binding.get("valuation_hits") or ()
    )


def valuation_summary(config: Mapping) -> str:
    """Use event prices and clocks, never the later report quote or Pi's reason."""
    binding = config.get("_trigger_context")
    if not isinstance(binding, Mapping) or not binding.get("valuation_hits"):
        return ""
    hits = binding["valuation_hits"]
    titles = []
    if any("on_hit" in hit for hit in hits):
        titles.append("油价条件命中 · 估值结果")
    if any("on_hit" not in h and "option_summary" not in h["observed"] for h in hits):
        titles.append("估值价格线命中")
    if has_option_hits(config):
        titles.append("期权条件命中")
    lines = [" · ".join(titles)]
    if any(
        hit.get("snapshot_ref", {}).get("reference")
        for hit in binding["valuation_hits"]
    ):
        from ..valuation.reference import NOTICE, disclosure

        lines[0] += " · " + NOTICE
    for hit in binding["valuation_hits"]:
        if "on_hit" in hit:
            lines.append(_oil_lines(hit))
            continue
        rule = hit["rule_ref"]
        stock = hit["identity"]
        observed = hit["observed"]
        if "option_summary" in observed:
            stamp = _source_time(observed["observed_at"], None)
            lines.append(
                f"规则 #{rule['number']} · {stock['symbol']} · 报价 {stamp}\n"
                + " ".join(observed["option_summary"].split())
            )
            continue
        condition = hit["condition"]
        scenario = _SCENARIOS[condition["scenario"]]
        reference = hit["snapshot_ref"].get("reference")
        rate = Decimal(str(condition["rate" if reference else "hurdle"])) * 100
        label = "参考折现率" if reference else "要求年回报率"
        currency = condition["currency"]
        stamp = _source_time(observed["observed_at"], stock.get("market"))
        # Newlines from the producer must not masquerade as another rule.
        name = " ".join(stock["name"].split())
        basis = " ".join(hit["model_basis"].split())
        # Preserve both prices exactly, including a boundary hit at full precision.
        line = (
            f"规则 #{rule['number']} · {name} {stock['symbol']} · "
            f"{scenario} · {label} {rate.normalize():f}%\n"
            f"命中价 {observed['last']} {currency} ≤ "
            f"阈值 {condition['value']} {currency} · {stamp}\n"
            f"估值依据 {basis} · "
            f"快照报价日 {hit['snapshot_ref']['quote_as_of']}"
        )
        if reference:
            line += "\n" + disclosure(hit["snapshot_ref"]["quality"])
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
