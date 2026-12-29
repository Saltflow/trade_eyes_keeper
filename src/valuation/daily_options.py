"""One XBorder spread batch per ETF per daily report. No orders or rules."""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from zoneinfo import ZoneInfo

from ..core.report_execution import runtime_path
from ..data.market_calendar import resolve_market_data_cutoff, resolve_market_session
from ..triggers.facts import MAX_LIVE_QUOTE_AGE_SECONDS
from . import Rejected
from .bear_call import SYMBOLS, ExportRunner, _day, _number, batch

logger = logging.getLogger(__name__)
CN = ZoneInfo("Asia/Shanghai")
LABELS = {"bear_call": "认购熊差", "bull_call": "认购牛差"}
METHODS = {"history": "长期历史", "rv20": "20 日波动", "rv60": "60 日波动"}
# Same one-lot research assumptions as XBorder. These are not account balances.
PARAMS = {
    "capital": 25000,
    "hurdle": 0.05,
    "first": 30,
    "last": 60,
    "method": "three_max",
    "markup": 0.20,
    "fee": 2,
    "slip": 0.0001,
}
TITLE = "ETF 期权估值 · 30–60 天认购价差"
NOTE = (
    "每腿 1 张，金额为元。资金上限 2.5 万，每方向列可负担组合中期望简单年化最高的一组，"
    "门槛 5%。卖收按买一，买付按卖一，净权利金未扣费。\n"
    "长期、20 日及 60 日波动调整中取平均净利最低的一种。到期净利含双腿往返费用和滑点，"
    "P10 偏低、P90 偏高，均为历史情景分位。\n"
    "保证金上浮 20%，开仓用 ETF 报价和卖腿最新成交价估算，非券商结算单。维持按组合申报成功计，"
    "到期前第 2 个交易日日终解除。两腿报价时间可能不同，成交前需复核。"
)


def _direction(data: dict, strategy: str) -> str:
    label = LABELS[strategy]
    if "error" in data:
        reason = {
            "stale_source": "报价日期不符",
            "option_incomplete_quotes": "双边报价不足或净收付异常",
            "option_incomplete_terms": "合约条款不全",
            "option_source_or_calculation_failed": "取数或估值失败",
        }.get(data["error"], "返回数据不完整")
        return f"{label} · 无法判断，{reason}"
    rows = data["priced"]
    count = f"可比 {len(rows)}/{data['evaluated']}"
    if not rows:
        return f"{label} · {count}，无符合期限及行权价的组合"
    # XBorder orders by funding eligibility, annual return and edge. Do not
    # silently replace a failed pick, or turn an unfunded spread into a trade.
    r = data["candidate"] or rows[0]
    if r["funded"] is False:
        return f"{label} · {count}，资金上限内无组合"
    if not all(
        _number(r.get(k))
        for k in (
            "p10",
            "p90",
            "sell_premium",
            "buy_premium",
            "short_margin_estimate",
            "annual_return",
            "net",
            "locked",
            "reserve",
            "peak",
            "loss",
            "option_limit",
            "credit",
            "required",
            "cost",
            "depth",
        )
    ):
        return f"{label} · {count}，缺利润分位、权利金或资金明细"
    legs = {leg["code"]: leg for leg in data["chain"]}
    sell, buy = legs[r["sell"]], legs[r["buy"]]
    bear = strategy == "bear_call"
    if not (
        0 <= data["passing"] <= len(rows) <= data["evaluated"]
        and bool(data["passing"]) == bool(data["candidate"])
        and r["funded"] is True
        and 0 < r["peak"] <= PARAMS["capital"]
        and all(len(code) == 8 and code.isdigit() for code in (r["sell"], r["buy"]))
        and r["chosen"] in METHODS
        and r["samples"] > 0
        and r["strategy"] == strategy
        and r["entry"] == data["next"]
        and r["expiry"] == sell["expiry"] == buy["expiry"]
        and PARAMS["first"]
        <= (_day(r["expiry"]) - _day(r["entry"])).days
        == r["dte"]
        <= PARAMS["last"]
        and sell["side"] == buy["side"] == "C"
        and (sell["strike"] < buy["strike"] if bear else sell["strike"] > buy["strike"])
        and sell["bid"] == r["bid"]
        and buy["ask"] == r["ask"]
        and r["depth"] >= 1
        and r["p10"] <= r["p90"]
        and 0 <= r["loss"] <= 1
        and (data["candidate"] is not None) == (r["annual_return"] >= PARAMS["hurdle"])
    ):
        raise ValueError("invalid spread")
    state = f"{data['passing']} 组达标" if data["candidate"] else "可比范围内未达标"
    limit = "最低净收" if bear else "最高净付"
    threshold = f"{limit} {r['required']:.2f}" if r["required"] > 0 else "无可接受正价"
    return (
        f"{label} · {state} · {count} · {r['expiry']} 到期（{r['dte']} 天）"
        f" · {METHODS[r['chosen']]} {r['samples']} 个窗口\n"
        f"卖 {sell['strike']:g}（{r['sell']}）收 {r['sell_premium']:.0f}，"
        f"买 {buy['strike']:g}（{r['buy']}）付 {r['buy_premium']:.0f}，"
        f"净{'收' if bear else '付'} {abs(r['credit']):.0f}，{threshold}\n"
        f"平均净利 {r['net']:+.2f} · 年化 {r['annual_return']:+.1%} · "
        f"P10 {r['p10']:+.0f} / P90 {r['p90']:+.0f} · 亏损占比 {r['loss']:.1%} · "
        f"最大亏损 {r['option_limit']:.0f}\n"
        f"卖腿开仓保证金约 {r['short_margin_estimate']:.0f} · 组合维持 {r['locked']:.0f} · "
        f"解除预留 {r['reserve']:.0f} · 资金占用 {r['peak']:.0f} · 摩擦 {r['cost']:.0f}"
    )


def _symbol(runner, symbol, now, deadline):
    try:
        session = resolve_market_session(symbol, as_of=now)
        live = session and session.is_open(now)
        if session and session.open <= now < session.close and not live:
            return f"{symbol} · 午休，暂无盘中估值"
        day = (
            now.date()
            if live
            else resolve_market_data_cutoff(symbol, now.date(), as_of=now).effective_end
        )
        requests = [
            {"operation": "value", "strategy": s, "params": PARAMS} for s in LABELS
        ]
        results = list(
            batch(
                runner,
                symbol,
                requests,
                lambda: False,
                deadline,
                "intraday" if live else "close",
                day,
            )
        )
        valid = [r for r in results if "error" not in r]
        heading = f"{symbol} · {day}"
        if valid:
            row = valid[0]
            if any(r["spot"] != row["spot"] or r["next"] != row["next"] for r in valid):
                raise ValueError("inconsistent snapshot")
            if live:
                stamp = datetime.fromisoformat(row["quote_time"]).astimezone(CN)
                observed = datetime.fromisoformat(row["observed_at"])
                age = (datetime.now(CN) - observed).total_seconds()
                if not (
                    session.is_open(stamp)
                    and stamp <= observed
                    and 0 <= age <= MAX_LIVE_QUOTE_AGE_SECONDS
                ):
                    return f"{heading} · 盘中快照时间无效"
            heading += f" {stamp:%H:%M:%S}" if live else " 收盘"
            heading += f" · ETF {row['spot']:g} · 拟开仓 {_day(row['next'])}"
        lines = []
        for item, key in zip(results, LABELS, strict=True):
            try:
                lines.append(_direction(item, key))
            except (KeyError, TypeError, ValueError, IndexError):
                lines.append(f"{LABELS[key]} · 无法判断，合约或估值明细校验失败")
        return heading + "\n" + "\n\n".join(lines)
    except Rejected as exc:
        reason = {
            "timeout": f"估值超时（{MAX_LIVE_QUOTE_AGE_SECONDS} 秒）",
            "engine_unavailable": "XBorder 不可用",
            "option_batch_unavailable": "未取得估值结果",
        }.get(exc.error["code"], "估值数据校验失败")
        return f"{symbol} · 无法判断，{reason}"
    except Exception as exc:  # noqa: BLE001 - isolate each ETF from the other
        logger.warning("期权日报 %s 未完成 (%s)", symbol, type(exc).__name__)
        return f"{symbol} · 无法判断，行情、引擎或合约校验失败"


def daily_options(config: dict) -> tuple[str, ...]:
    """Freeze once before channel rendering. Failure must not suppress equities."""
    try:
        settings = (
            config.get("interactive", {})
            .get("feishu", {})
            .get("assistant", {})
            .get("valuation", {})
        )
        if not settings.get("enabled") or not config.get("report", {}).get(
            "daily_options", True
        ):
            return ()
        runner = ExportRunner(
            Path(settings["python"]),
            Path(settings["engine"]),
            runtime_path(config).parent / "valuation",
        )
        now = datetime.now(CN)
        # A cold history fetch may span several trigger polls. Bound both
        # concurrent batches by one snapshot lifetime so neither ages out.
        deadline = time.monotonic() + MAX_LIVE_QUOTE_AGE_SECONDS
        with ThreadPoolExecutor(max_workers=len(SYMBOLS)) as pool:
            jobs = [
                pool.submit(_symbol, runner, code, now, deadline) for code in SYMBOLS
            ]
            return (TITLE, *(j.result() for j in jobs), NOTE)
    except Exception as exc:  # noqa: BLE001 - optional section cannot stop stock reports
        logger.warning("期权日报不可用 (%s)", type(exc).__name__)
        return TITLE, "510300、588000 · XBorder 不可用，未估值"
