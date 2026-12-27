"""Rule-specific option facts in the existing market sample. No timer or delivery."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from ..data.market_calendar import resolve_market_session
from ..valuation.bear_call import batch
from .facts import LOCAL_ZONE, MAX_LIVE_QUOTE_AGE_SECONDS, FactValue
from .models import timestamp


def condition(option: dict) -> dict:
    key = json.dumps(option, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(key.encode()).hexdigest()
    return {"field": f"options.{option['symbol']}.{digest}", "op": "eq", "value": 1}


def _decision(item, option):
    """Return a valid hit or miss. Insufficient coverage cannot end an episode."""
    k, params = option["strategy"], option["params"]
    if item["status"] == "incomplete":
        raise ValueError("incomplete")
    if option["operation"] == "protect":
        rows = [r for r in item["rows"] if k in ("any", r["strategy"])]
        hits = [r for r in rows if r["tested"] and r["meets"]]
        if not hits:
            if not rows or item["omitted"] or any(not r["tested"] for r in rows):
                raise ValueError("incomplete")
            return False, ""
        lines = []
        for row in hits:
            codes = iter(row["codes"])
            legs = []
            if row["sold"] is not None:
                legs.append(f"卖购{row['sold']}({next(codes)})")
            if row["bought"] is not None:
                side = "沽" if row["strategy"] in ("collar", "protective_put") else "购"
                legs.append(f"买{side}{row['bought']}({next(codes)})")
            lines.append(
                f"{row['name']} {row['expiry']} {' '.join(legs)} ×{row['n']}组，"
                f"净付{row['debit']:.2f}元，上限{row['limit']:.2f}元（负数为收），"
                f"费用及滑点{row['cost']:.2f}元，敞口{params['exposure']:g}元，"
                f"到期跌{params['shock']:.1%}盈亏{row['stress']:+.2f}元"
                f"（容许亏损{params['loss']:.1%}），对称上涨让利{row['upside_cost']:.2f}元"
            )
        gaps = (
            f"；排除{len(item['omitted'])}个缺同步报价合约" if item["omitted"] else ""
        )
        return True, "；".join(lines) + gaps + "。到期压力测试不代表最大回撤。"
    row = item["candidate"]
    if not row:
        if not item["priced"] or len(item["priced"]) != item["evaluated"]:
            raise ValueError("incomplete")
        return False, ""
    if row["annual_return"] < params["hurdle"] or row["depth"] < 1:
        raise ValueError("inconsistent_candidate")
    bull = k == "bull_call"
    sell = row.get("high" if bull else "low", row.get("call"))
    buy = row.get("low" if bull else "high", row.get("put"))
    side = "购" if "high" in row else "沽"
    short = f"卖购{sell}({row['sell']})" if row["sell"] else ""
    long = f"买{side}{buy}({row['buy']})" if row["buy"] else ""
    limit = "最多净付" if bull else "最低净收"
    return True, (
        f"{item['coverage'][k]['label']} {row['expiry']} {short} {long} 各一张，"
        f"净收{row['credit']:.2f}元（负数为付），{limit}{row['required']:.2f}元，"
        f"费用及滑点{row['cost']:.2f}元，占用{row['peak']:.2f}元，"
        f"{row['dte']}天期望{row['holding_return']:.2%}，简单年化{row['annual_return']:.2%}"
        f" ≥ {params['hurdle']:.2%}，历史情景亏损占比{row['loss']:.2%}。"
        f"同步可比{len(item['priced'])}/{item['evaluated']}。"
    )


def _fact(option, data, session, mode, at):
    if "error" in data:
        raise ValueError(data["error"])
    symbol = option["symbol"]
    source = session.close
    if mode == "intraday":
        source = datetime.fromisoformat(data["quote_time"])
        received = datetime.fromisoformat(data["observed_at"])
        if not (
            session.is_open(source) and source <= received <= at and session.is_open(at)
        ):
            raise ValueError("invalid_source_time")
    hit, summary = _decision(data, option)
    return FactValue(
        security=symbol,
        as_of=source,
        observed_at=at,
        currency="CNY",
        status="available" if mode == "intraday" else "sampled",
        source="XBorder · 新浪同步盘口" if mode == "intraday" else "XBorder · 收盘",
        value={"last": int(hit), "option_summary": summary, "spot": data["spot"]},
    )


def _symbol(group, runner, clock, cancelled, slot, deadline):
    now = clock()
    symbol = next(iter(group.values()))["symbol"]
    session = resolve_market_session(symbol, as_of=now)
    if session is None or not (session.is_open(now) or slot and now >= session.close):
        return {path: FactValue(error="outside_session") for path in group}
    if runner is None:
        raise ValueError("engine_unavailable")
    mode = "intraday" if now < session.close else "close"
    results = batch(
        runner,
        symbol,
        group.values(),
        cancelled,
        deadline,
        mode,
        now.astimezone(LOCAL_ZONE).date(),
    )
    facts = {}
    for (path, option), data in zip(group.items(), results, strict=True):
        try:
            facts[path] = _fact(option, data, session, mode, clock())
        except (KeyError, ValueError, TypeError, IndexError, StopIteration) as exc:
            facts[path] = FactValue(error=str(exc) or "invalid_response")
    return facts


def collect(active, runner, clock, cancelled, slot, budget):
    """Fan out only the two supported symbols within one evaluation job."""
    groups, facts = {}, {}
    for entry in active:
        rule = entry.get("valuation_binding", {})
        if "option" not in rule or entry.get("option_consumed") or cancelled():
            continue
        if (
            not timestamp(rule["effective_at"])
            <= clock()
            < timestamp(rule["expires_at"])
        ):
            continue
        option = rule["option"]
        groups.setdefault(option["symbol"], {})[condition(option)["field"]] = option
    if not groups:
        return {}
    deadline = time.monotonic() + budget
    with ThreadPoolExecutor(len(groups)) as workers:
        futures = {
            workers.submit(
                _symbol, group, runner, clock, cancelled, slot, deadline
            ): group
            for group in groups.values()
        }
        for future, group in futures.items():
            try:
                facts.update(future.result())
            except Exception as exc:  # noqa: BLE001 - never take down unrelated quote rules
                reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                logging.getLogger(__name__).warning("Option batch: %s", reason)
                facts.update({path: FactValue(error=reason) for path in group})
    return facts


def observation(rule, snapshot, now, since):
    option = rule["option"]
    path = condition(option)["field"]
    fact = getattr(snapshot, "options", {}).get(path)
    if not fact or fact.status not in ("sampled", "available"):
        return None, (fact.error if fact else None) or "option_unavailable"
    if (
        rule["condition"]["field"] != path
        or fact.security != option["symbol"]
        or not fact.as_of <= fact.observed_at <= now
        or (since and fact.observed_at < since)
        or now - fact.observed_at > timedelta(seconds=MAX_LIVE_QUOTE_AGE_SECONDS)
        or (
            fact.status == "available"
            and now - fact.as_of > timedelta(seconds=MAX_LIVE_QUOTE_AGE_SECONDS)
        )
        or (fact.status == "sampled" and not since)
    ):
        return None, "stale_option"
    return dict(
        fact.value,
        observed_at=fact.as_of.isoformat(),
        collected_at=fact.observed_at.isoformat(),
        source=fact.source,
        currency=fact.currency,
    ), ""
