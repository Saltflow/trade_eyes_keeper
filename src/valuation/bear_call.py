"""Read-only XBorder request adapter. No strategy or order logic in TEK."""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

from . import TIMEOUT_SECONDS, Rejected
from .contracts import decode_object
from .runner import ExportRunner

SYMBOLS = ("510300", "588000")
COLLAR_TIERS = {"book": "当前盘口", "target": "目标挂单", "mixed": "混合行权价"}
STRATEGIES = {"covered_call", "protective_put", "collar", "bear_call", "bull_call"}


def _require(ok: bool) -> None:
    if not ok:
        raise Rejected("invalid_response")


def _day(value: object) -> date:
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise Rejected("invalid_response") from None
    _require(day.isoformat() == value)
    return day


def _number(value: object) -> bool:
    return type(value) in (float, int) and math.isfinite(value)


def _echo(actual: dict, requested: dict) -> bool:
    return isinstance(actual, dict) and all(
        key in actual
        and actual[key] == value
        and isinstance(actual[key], bool) == isinstance(value, bool)
        for key, value in requested.items()
    )


def _legs(strategy: str) -> tuple[bool, bool]:
    return strategy != "protective_put", strategy != "covered_call"


def collar_plan(item: dict, row: dict, tier: str) -> dict:
    """Validate the requested tier only. An older engine has only the book row."""
    if "plans" not in row and tier == "book":
        return row
    plans = row.get("plans")
    if not isinstance(plans, dict) or tier not in plans or tier not in COLLAR_TIERS:
        raise ValueError("collar_tier_unavailable")
    plan = plans[tier]
    if not isinstance(plan, dict) or not (
        plan.get("tier") == tier
        and type(plan.get("n")) is int
        and 0 < plan["n"] * 10_000 <= item["locked"]
        and all(
            _number(plan.get(f))
            for f in (
                "stress",
                "debit",
                "limit",
                "cost",
                "upside",
                "buffer",
                "coverage",
            )
        )
        and 0 < plan["coverage"] <= 1
        and plan.get("meets") is (plan["debit"] <= plan["limit"])
        and isinstance(plan.get("legs"), list)
        and (tier == "mixed" or len(plan["legs"]) == 2)
    ):
        raise ValueError("invalid_collar_plan")
    chain = {x["code"]: x for x in item["chain"] if x["expiry"] == row["expiry"]}
    totals, waiting = {"C": 0, "P": 0}, False
    for leg in plan["legs"]:
        quote = chain.pop(leg["code"])
        side = leg["side"]
        if not (
            side in totals
            and side == quote["side"]
            and "reason" not in quote
            and type(leg["n"]) is int
            and leg["n"] > 0
            and type(leg["depth"]) is int
            and leg["depth"] > 0
            and leg["depth"] == quote["lots"][0 if side == "C" else 1]
            and leg["price"] == quote["bid" if side == "C" else "ask"]
            and leg["strike"] == quote["strike"]
            and leg["stamp"] == quote["stamp"]
        ):
            raise ValueError("invalid_collar_leg")
        totals[side] += leg["n"]
        waiting |= leg["n"] > leg["depth"]
    if (
        totals["C"] != plan["n"]
        or totals["P"] != plan["n"]
        or waiting is not plan.get("waiting")
        or waiting
        and tier != "target"
        or tier == "book"
        and not _echo(
            plan,
            {
                k: row[k]
                for k in ("codes", "n", "meets", "stress", "debit", "limit", "cost")
            },
        )
    ):
        raise ValueError("inconsistent_collar_plan")
    return plan


def _validate_quote(item: dict, locked: int) -> None:
    _require(
        item.get("mode") == "quote"
        and item.get("status") == "ok"
        and type(item.get("locked")) is int
        and item["locked"] == locked
        and _number(item.get("spot"))
        and item["spot"] > 0
        and isinstance(item.get("rows"), list)
        and item["rows"]
    )
    groups = {}
    for row in item["rows"]:
        _require(isinstance(row, dict))
        k = row.get("strategy")
        expiry = _day(row.get("expiry"))
        seen = groups.setdefault(expiry, set())
        _require(isinstance(k, str) and k in STRATEGIES and k not in seen)
        seen.add(k)
        _require(
            expiry > _day(item["end"])
            and type(row.get("tested")) is int
            and row["tested"] >= 0
            and type(row.get("meets")) is bool
        )
        if not row["tested"]:
            _require(not row["meets"] and not row.get("codes") and not row.get("n"))
            continue
        codes = row.get("codes")
        _require(
            type(row.get("n")) is int
            and row["n"] > 0
            and isinstance(codes, list)
            and len(codes) == sum(_legs(k))
            and all(isinstance(c, str) and c.strip() for c in codes)
            and len(set(codes)) == len(codes)
            and all(
                _number(row.get(f))
                for f in ("stress", "debit", "limit", "coverage", "cost", "upside_cost")
            )
            and 0 < row["coverage"] <= 1
            and row["meets"] == (row["debit"] <= row["limit"])
        )
        if k in ("covered_call", "collar"):
            # XBorder only returns standard ETF contracts (10,000 shares).
            _require(row["n"] * 10_000 <= locked)
    _require(all(s == STRATEGIES for s in groups.values()))


def validate(
    result: dict,
    symbol: str,
    rc: int,
    params: dict,
    *,
    operation: str = "value",
    locked: int = 0,
    expected_end: date | None = None,
    sampling: str | None = None,
) -> dict:
    item = result.get("options")
    if not isinstance(item, dict):
        raise Rejected("calculation_error", "calculation")
    state = item.get("status")
    pick = item.get("candidate")
    if not (
        symbol in SYMBOLS
        and item.get("symbol") == symbol
        and operation in ("value", "protect")
        and item.get("operation") == operation
        and state in ("ok", "no_solution", "incomplete")
        and rc == (3 if state == "incomplete" else 0)
        and isinstance(item.get("gaps"), list)
        and bool(item["gaps"]) == (state == "incomplete")
    ):
        raise Rejected("invalid_response")
    end = _day(item.get("end"))
    intraday = sampling == "intraday"
    _require(item.get("sampling", "close") == (sampling or "close"))
    if intraday:
        _require(
            _day(item.get("history_end")) < end
            and item.get("quote_time")
            and item.get("observed_at")
        )
    if expected_end is not None and end != expected_end:
        raise Rejected("stale_source", "calculation")
    if operation == "protect":
        _require(_echo(item.get("params"), params))
        _validate_quote(item, locked)
        return item
    strategy = params.get("strategy", "bear_call")
    _require(
        isinstance(item.get("summary"), str)
        and item["summary"].strip()
        and _echo(item.get("policy"), {"strategy": strategy, **params})
        and isinstance(item.get("priced"), list)
        and "candidate" in item
        and (pick is None) == (state != "ok")
    )
    if state == "ok":
        _require(isinstance(pick, dict) and pick in item["priced"])
        k = pick.get("strategy")
        _require(
            isinstance(k, str)
            and k in STRATEGIES
            and (
                k == strategy
                or strategy == "holdings"
                and k in ("covered_call", "protective_put", "collar")
            )
            and pick.get("funded") is True
            and _number(pick.get("edge"))
            and pick["edge"] >= 0
            and _number(pick.get("annual_return"))
            and pick.get("entry") == item.get("next")
            and (
                end == _day(pick.get("entry"))
                if intraday
                else end < _day(pick.get("entry"))
            )
            and _day(pick.get("entry"))
            < _day(pick.get("exit"))
            <= _day(pick.get("expiry"))
        )
        for key, required in zip(("sell", "buy"), _legs(k)):
            code = pick.get(key)
            _require(
                isinstance(code, str) and code.strip() if required else code is None
            )
        _require(pick.get("sell") != pick.get("buy"))
    return item


def query(
    runner: ExportRunner,
    symbol: str,
    params: dict,
    cancelled: Callable[[], bool] = lambda: False,
    *,
    operation: str = "value",
    locked: int = 0,
    expected_end: date | None = None,
    sampling: str | None = None,
    deadline: float | None = None,
) -> tuple[dict, str]:
    if (
        symbol not in SYMBOLS
        or not isinstance(params, dict)
        or operation not in ("value", "protect")
    ):
        raise Rejected("product_unsupported")
    request_body = {"params": params}
    if sampling is not None:
        if sampling not in ("close", "intraday"):
            raise Rejected("invalid_request")
        request_body["sampling"] = sampling
    if type(locked) is not int or locked < 0 or (operation == "value" and locked):
        raise Rejected("invalid_request")
    if operation == "protect":
        request_body.update(mode="quote", locked=locked)
    runner._verify_installation()
    runner.root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=runner.root) as work:
        request, result, report = [
            Path(work) / n for n in ("in.json", "out.json", "out.md")
        ]
        request.write_text(json.dumps(request_body, allow_nan=False), encoding="utf8")
        rc, _ = runner._run(
            [
                "options",
                operation,
                symbol,
                "--input",
                str(request),
                "--json",
                str(result),
                "--out",
                str(report),
            ],
            deadline if deadline is not None else time.monotonic() + TIMEOUT_SECONDS,
            cancelled,
        )
        if not result.is_file() or not report.is_file():
            raise Rejected("profile_unsupported")
        item = validate(
            decode_object(result.read_bytes()),
            symbol,
            rc,
            params,
            operation=operation,
            locked=locked,
            expected_end=expected_end,
            sampling=sampling,
        )
        markdown = report.read_text(encoding="utf8")
        if (
            not markdown.startswith(f"# {symbol} ")
            or item["end"] not in markdown.splitlines()[0]
        ):
            raise Rejected("invalid_response")
        return item, markdown


def batch(runner, symbol, options, cancelled, deadline, mode, day):
    """Use the normal close contract after hours. Intraday must be explicit."""
    requests, indices = [], []
    for option in options:
        entry = {"operation": option["operation"], "params": dict(option["params"])}
        if entry["operation"] == "protect":
            entry.update(mode="quote", locked=option["locked"])
        else:
            entry["params"]["strategy"] = option["strategy"]
        # All collar tiers use the same XBorder response and order book.
        if entry not in requests:
            requests.append(entry)
        indices.append(requests.index(entry))
    body = {"requests": requests}
    if mode == "intraday":
        body["sampling"] = mode
    runner._verify_installation()
    runner.root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=runner.root) as work:
        request, result, report = (
            Path(work) / x for x in ("in.json", "out.json", "out.md")
        )
        request.write_text(json.dumps(body, allow_nan=False), encoding="utf8")
        rc, _ = runner._run(
            [
                "options",
                "batch",
                symbol,
                "--input",
                str(request),
                "--json",
                str(result),
                "--out",
                str(report),
            ],
            deadline,
            cancelled,
        )
        if rc not in (0, 3) or not result.is_file():
            raise Rejected("option_batch_unavailable")
        item = decode_object(result.read_bytes())["options"]
        rows = item["results"]
        _require(
            item["symbol"] == symbol
            and item["operation"] == "batch"
            and len(rows) == len(requests)
        )
        if mode == "intraday":
            _require(len({x["quote_time"] for x in rows if x.get("quote_time")}) <= 1)
        for index in indices:
            req, row = requests[index], rows[index]
            if row.get("status") == "error":
                yield {"error": "option_source_or_calculation_failed"}
                continue
            if row.get("status") == "incomplete":
                yield {"error": "option_incomplete_" + str(row.get("reason", "quotes"))}
                continue
            try:
                yield validate(
                    {"options": row},
                    symbol,
                    0,
                    req["params"],
                    operation=req["operation"],
                    locked=req.get("locked", 0),
                    expected_end=day,
                    sampling=mode,
                )
            except Rejected as exc:
                yield {"error": exc.error["code"]}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="按需读取 XBorder 单笔期权估值或敞口保护报价"
    )
    parser.add_argument("--operation", choices=("value", "protect"), default="value")
    parser.add_argument(
        "--locked", type=int, default=0, help="保护报价可锁定的同标的 ETF 份额"
    )
    parser.add_argument("--expected-end", type=date.fromisoformat)
    parser.add_argument("--sampling", choices=("close", "intraday"))
    parser.add_argument("--engine", type=Path, required=True)
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    parser.add_argument("--params", type=json.loads, default={})
    parser.add_argument("--symbol", choices=SYMBOLS)
    args = parser.parse_args()
    runner = ExportRunner(
        args.python.resolve(), args.engine.resolve(), Path("cache/bear_call")
    )
    status = 0
    if args.locked and not args.symbol:
        parser.error("指定可锁定份额时需指定单一标的")
    for symbol in (args.symbol,) if args.symbol else SYMBOLS:
        try:
            item, report = query(
                runner,
                symbol,
                args.params,
                operation=args.operation,
                locked=args.locked,
                expected_end=args.expected_end,
                sampling=args.sampling,
            )
            print(report)
            if item["status"] == "incomplete":
                status = 1
        except (ValueError, OSError) as exc:
            print(f"{symbol} 未取得有效估值 · {exc}", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
