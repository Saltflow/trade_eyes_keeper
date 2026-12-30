"""XBorder export/3 fund packages. Project published points only, never price a fund."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from zoneinfo import ZoneInfo

from ..data.market_calendar import resolve_market_data_cutoff
from . import Rejected
from .identity import resolve
from .profiles import digest

GRID = "xborder.grid/1"
SCHEMA = "xborder.export/3"
PRODUCTS = ("etf", "reit")
TEMPLATE = "tek.fund/1"
KEYS = ("low", "base", "high")
ROLES = ("sensitivity", "buy", "sell")
UNSUPPORTED = "基金估值不支持挂线，不能用股票规则或普通触发器替代。"
# XBorder be2fe58 providers/etf.py and fund_coverage. Only index DCF requires
# seven consecutive complete years, never fill gaps or apply this to holdings.
HISTORY_YEARS = 7
MIN_TRADING_DAYS = 60
_SCHEMA = json.loads(
    (
        Path(__file__).parents[2] / "docs/design/xborder_export_v3.schema.json"
    ).read_bytes()
)
if (
    digest(_SCHEMA)
    != "897ca3de631b1b2a5de6935a582633de2b229097277538bdb58010a186fed998"
):
    raise RuntimeError("XBorder fund schema digest mismatch")
VALIDATOR = Draft202012Validator(_SCHEMA, format_checker=FormatChecker())
V3_SYMBOLS = {b["properties"]["symbol"]["const"] for b in _SCHEMA["oneOf"]}


def not_valued(*, short_history: bool = False) -> Rejected:
    if short_history:
        return Rejected(
            "not_valued",
            message=f"指数历史不足或无法核验，要求连续 {HISTORY_YEARS} 个完整年度，每年至少 {MIN_TRADING_DAYS} 个交易日，不补齐。",
        )
    return Rejected(
        "not_valued",
        message="基金未通过估值核验或无完整三档，不能用净值或其他模型补价。",
    )


def refusal(reasons: list[str]) -> Rejected:
    # Retain a stable diagnostic without passing arbitrary subprocess text to Pi.
    for fragment, message in (
        ("股息率", "指数股息率缺失或与估值日不一致，无法推算分配。"),
        ("清算", "项目期限、剩余现金或清算成本证据不足，无法给出条件折现价。"),
        ("成分资料", "持仓成分资料缺失，无法复核每份盈利。"),
    ):
        if any(fragment in reason for reason in reasons):
            return Rejected("not_valued", message=message)
    return not_valued(
        short_history=any(
            "完整年度历史，少于" in reason or "历史不足" in reason for reason in reasons
        )
    )


def _check(ok: bool) -> None:
    if not ok:
        raise Rejected("invalid_package")


def _observed(stamp: str, now: datetime) -> None:
    if len(stamp) == 10:
        valid = (
            date.fromisoformat(stamp)
            <= now.astimezone(ZoneInfo("Asia/Shanghai")).date()
        )
    else:
        valid = datetime.fromisoformat(stamp.replace("Z", "+00:00")) <= now
    if not valid:
        raise Rejected("stale_source")


def _sources(env: dict, raw: dict, now: datetime) -> None:
    """Bind each URL, digest and retrieval date to the same piece of evidence."""
    sources = env["quality"]["sources"]
    if env["valuation_basis"] == "lifecycle_distributions":
        _check(
            sources
            == [
                dict(row, origin=f"quality.sources/{n}")
                for n, row in enumerate(raw["quality"]["sources"])
            ]
        )
    # Index series put several URLs and their hashes in one record. Other
    # routes nest evidence under components, filings or the cache manifest.
    records = []
    pending = [raw]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            fields = {v for v in node.values() if isinstance(v, str)}
            if any(v.startswith(("https://", "http://")) for v in fields):
                records.append(fields)
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    for source in sources:
        fields = {source["url"], source["source_date"]}
        if source["sha256"]:
            fields.add(source["sha256"])
        else:
            _check(
                source["date_basis"] == "核验" or source["origin"] == "profile_fallback"
            )
        _check(any(fields <= record for record in records))
        _observed(source["source_date"], now)
        if source["observed"]:
            _observed(source["observed"], now)


def _index_grid(raw: dict) -> dict:
    m, evidence = raw["etf_metrics"], raw["quality"]["evidence"]
    year = date.fromisoformat(raw["target"]["current_price_date"]).year
    years = list(range(year - HISTORY_YEARS, year))
    annual = m.get("annual") or []
    days = [r["sample_days"] for r in annual]
    if not (
        years == m.get("years") == evidence.get("years") == [r["year"] for r in annual]
        and days == evidence.get("sample_days")
        and all(type(n) is int and n >= MIN_TRADING_DAYS for n in days)
    ):
        raise not_valued(short_history=True)
    _check(
        evidence["mapping_verified"] is True
        and evidence["index_code"] == m["index_code"]
        and evidence["quote_date"] == raw["target"]["current_price_date"]
        and evidence["as_of"] == m["as_of"]
    )
    if set(raw["valuations"]) != set(KEYS):
        raise not_valued()
    grid = {}
    for key, row in raw["valuations"].items():
        grid[key] = {}
        for role in ROLES:
            rate, price = raw["hurdles"][role], row[role + "_price_quote"]
            _check(
                type(price) in (int, float)
                and price > 0
                and 0 < rate < 1
                and price == row["hurdle_prices_quote"][str(rate)]
            )
            grid[key][role] = {"price": price, "rate": rate}
    return grid


def _legacy(env: dict, raw: dict, grid: dict) -> dict:
    """The producer still publishes mainland numeric-index ETFs as export/1."""
    d, m, q = env["etf"], raw["etf_metrics"], raw["quality"]
    evidence = q["evidence"]
    _check(
        d["valuation_basis"] == "etf_index"
        and not d["model_failure"]
        and d["generated_at"] == raw["generated_at"]
        and d["risks"] == raw["risks"]
        and env["currency"] == "CNY"
        and evidence["unit"] == "CNY/份"
        and env["hurdles"] == raw["hurdles"]
        and d["index"]["years"] == m["years"]
        and all(m[k] == v for k, v in d["index"].items())
        and set(d["scenarios"]) == set(KEYS)
        and all(
            raw["valuations"][k][field] == value
            for k, row in d["scenarios"].items()
            for field, value in row.items()
        )
    )
    sources = [
        {
            k: r[k]
            for k in ("url", "retrieved_at", "sha256", "stale", "refresh_failed")
            if k in r
        }
        for r in raw["cache_manifest"]
    ]
    _check(bool(sources) and sources == env["sources"])
    return {
        "product": env["product"],
        "model": raw["driver_model"]["profile"],
        "profile": "etf",
        "valuation_basis": d["valuation_basis"],
        "unit": evidence["unit"],
        "price": env["price"],
        "currency": env["currency"],
        "quote_as_of": env["quote_as_of"],
        "as_of": evidence["as_of"],
        "generated_at": d["generated_at"],
        "reference": False,
        "artifacts": env["artifacts"],
        "quality": {
            "grade": q["grade"],
            "selected_route": q["selected_route"],
            "limitations": [evidence["summary"], *d["risks"]],
            "sources": sources,
        },
        "inputs": {"index": d["index"], "grid": grid},
        "hurdle_basis": "scenario_grid",
        "scenarios": {k: grid[k]["buy"] for k in KEYS},
        "hurdles": grid["base"],
        "meaning": "指数基金每份分配现值，仅供研究。",
    }


def _discount(env: dict, raw: dict, text: str) -> None:
    basis = env["valuation_basis"]
    _check(raw["valuations"] == {})
    if env["product"] == "reit":
        i = raw["inputs"]
        _check(
            raw["schema_version"] == "reference-report-1"
            and raw["code"] == env["symbol"]
            and env["symbol"] in text
            and raw["unit"] == env["unit"]
            and raw["status"] == "reference"
            and raw["as_of"] == env["as_of"]
            and i["quote"] == env["price"]
            and i["quote_date"] == env["quote_as_of"]
            and env["inputs"]
            == dict(
                {k: i[k] for k in env["inputs"] if k in i},
                annual_per_unit=i["cash_basis"]["effective_annual_per_unit"],
                periods=len(i["cash_flows"]),
            )
        )
        metrics, field = raw, "price"
    else:
        metrics = raw["etf_metrics"]
        field = "value_sgd" if basis == "sti_distribution" else "value_cny"
        evidence = raw["quality"]["evidence"]
        c = evidence["calculation"]
        if basis == "sti_distribution":
            _check(
                all(c[k] == v for k, v in env["inputs"].items() if k != "index_code")
            )
        else:
            if not env["reference"]:
                _check(
                    env["quality"]["limitations"]
                    == [evidence["summary"], evidence["fx_basis"], *raw["risks"]]
                    and env["quality"]["reject_if"] == evidence["reject_if"]
                )
            _check(
                env["as_of"] == evidence["inputs"]["book"]["as_of"]
                and all(
                    c[k] == v
                    for k, v in env["inputs"].items()
                    if k != "unpriced_weight"
                )
                and env["inputs"]["unpriced_weight"]
                == c["zero_weight" if env["reference"] else "residual"]
            )
    _check(set(metrics["scenarios"]) == set(KEYS))
    for key, role in zip(KEYS, ROLES):
        point, original = env["scenarios"][key], metrics["scenarios"][key]
        price, rate = point["price"], point["rate"]
        _check(
            point == env["hurdles"][role]
            and rate == original["rate"]
            and price == original[field]
        )
        if env["reference"]:
            _check(
                original["role"] == role and metrics[role + "_price_reference"] == price
            )
        if env["product"] == "etf":
            _check(rate == raw["hurdles"][role])


def _trust(env: dict, raw: dict, text: str) -> None:
    # The producer publishes fixed-base hurdles separately. Do not recompute
    # them from DPU/exit cash flows, or substitute the operating cases.
    model, evidence = raw["model"], raw["quality"]["evidence"]
    quote = evidence["inputs"]["quote"]
    _check(
        raw["status"] == "ok"
        and raw["instrument_type"] == "reit"
        and env["name"] == raw["name"]
        and env["symbol"] == raw["code"]
        and env["symbol"] in text
        and raw["exchange"] == env["exchange"]
        and env["currency"] == raw["currency"] == quote["currency"]
        and env["quote_as_of"] == quote["observed"]
        and env["price"] == raw["price"] == quote["price"]
        and env["as_of"] == raw["as_of"][:10]
        and len(raw["discount_rates"]) == len(KEYS)
        and set(model["scenarios"]) == set(KEYS)
        and all(
            model[k] == env["inputs"][k]
            for k in ("exit_anchor", "growth", "horizon_years")
        )
        and not raw.get("valuations")
        and env["quality"]["limitations"]
        == [evidence["assumptions"], evidence["limitations"]]
        and env["quality"]["reject_if"] == evidence["reject_if"]
    )
    for n, (key, role) in enumerate(zip(KEYS, ROLES)):
        point, case = env["scenarios"][key], model["scenarios"][key]
        _check(
            point["price"] == case["value_sgd"]
            and point["rate"]
            == case["discount"]
            == raw["discount_rates"][n]
            == env["hurdles"][role]["rate"]
            and all(
                case[k] == v for k, v in env["inputs"]["distributions"][key].items()
            )
        )
    _check(env["hurdles"]["buy"] == env["scenarios"]["base"])


def _conditional_reit(env: dict, raw: dict, markdown: str, now: datetime) -> dict:
    """Read only the issuer's finite lifecycle grid. Never infer a sale price."""
    from ..ah_quotes import fund_listing

    symbol, d, fund = env["symbol"], env["reit"], raw["fund"]
    path, a = raw["lifecycle"], d["assumptions"]
    _check(
        raw["schema_version"] == "reit-valuation-3"
        and raw["instrument_type"] == "reit"
        and not raw.get("data_errors")
        and raw["code"] == fund["code"] == symbol
        and fund_listing(symbol) == (symbol, d["exchange"])
        and fund["exchange"] == d["exchange"]
        and fund["name"] == env["name"]
        and symbol in markdown
        and fund["shares"] == d["shares"]
        and d["shares"] > 0
        and raw["status"] == d["status"] == path["status"] == "conditional"
        and raw["as_of"] == d["as_of"] < path["horizon"] == d["lifecycle"]["horizon"]
        and raw["hurdles"] == env["hurdles"]
        and d["gaps"] == raw["gaps"]
        and all(raw["assumptions"][k] == v for k, v in a.items())
        and env["currency"] == raw["quote"]["currency"] == "CNY"
        and env["price"] == raw["price"]
        and env["quote_as_of"] == raw["quote"]["timestamp"]
        and not raw["quote"].get("conflict")
        and env["sources"]
    )
    _observed(d["as_of"], now)
    for s in env["sources"]:
        _observed(s["retrieved_at"], now)
        _check(
            not s["stale"]
            and not s.get("refresh_failed")
            and s["sha256"]
            and any(
                all(src.get(k) == v for k, v in s.items())
                for src in raw["input_sources"]
            )
        )
    if env["price"] is not None:
        cutoff = resolve_market_data_cutoff(symbol, date.max, as_of=now)
        _observed(env["quote_as_of"], now)
        _check(
            env["quote_as_of"][:10] == cutoff.effective_end.isoformat()
            and float(raw["quote"]["price"]) == env["price"]
            and raw["quote"]["source"] in raw["input_sources"]
        )
    else:
        _check(
            env["quote_as_of"] is None
            and path["irr"] is None
            and raw["quote"]["status"] == "unavailable"
        )
    points = {}
    for role in ROLES:
        rate = env["hurdles"][role]
        row = d["lifecycle"]["hurdle_prices"][str(rate)]
        _check(
            not row["cost_exceeds_value"]
            and row["price"] > 0
            and path["hurdle_prices"][str(rate)]["price"] == row["price"]
        )
        points[role] = {"rate": rate, "price": row["price"]}
    stress, buy, sell = points.values()
    _check(
        stress["rate"] > buy["rate"] > sell["rate"] > 0
        and stress["price"] < buy["price"] < sell["price"]
    )
    warning = "合同期与剩余现金采用研究假设，详见报告。"
    return {
        "product": env["product"],
        "symbol": symbol,
        "currency": env["currency"],
        "price": env["price"],
        "quote_as_of": env["quote_as_of"],
        "reference": False,
        "conditional": True,
        "unit": "CNY/份",
        "valuation_basis": "lifecycle",
        "hurdle_basis": "discount_only",
        "as_of": d["as_of"],
        "scenarios": dict(zip(KEYS, points.values())),
        "hurdles": points,
        "inputs": a,
        "quality": {
            "grade": raw["quality"]["grade"],
            "sources": env["sources"],
            "limitations": [raw["quality"]["reason"], *d["gaps"]],
        },
        "meaning": f"仅按存续期至 {path['horizon']}、增长 {a['growth']:.1%}、分派 {a['payout']:.1%} 折现。{warning}",
    }


def _published_grid(env: dict, raw: dict, now: datetime) -> dict:
    """Inspect the signed-off outputs. Forecasts and evidence policy live in XBorder."""
    from math import isfinite

    def number(value):
        return type(value) in (int, float) and isfinite(value)

    r, q, target = env["research"], env["quality"], raw["target"]
    identity = resolve(env["symbol"], env["product"])
    _check(
        env["product"] == raw["instrument_type"] == "etf"
        and env["symbol"] == target["company"] == identity["symbol"]
        and env["name"] == target["name"]
        and env["reference"] is False
        and env["currency"] == identity["currency"] == target["price_currency"]
        and env["unit"] == env["currency"] + "/份"
        and number(env["price"])
        and env["price"] == target["current_price"] > 0
        and env["quote_as_of"] == target["current_price_date"]
        and env["generated_at"] == raw["generated_at"]
        and env["producer_version"] == raw["engine_version"]
        and q["grade"] == raw["quality"]["grade"] == "B"
        and raw["quality"]["status"] == "qualified"
        and raw["quality"]["missing"] == []
        and env["valuation_basis"] == q["selected_route"] == raw["valuation_basis"]
        and env["as_of"] == raw["quality"]["evidence"]["as_of"]
        and not raw.get("model_failure")
        and r == raw["research"]
        and r["capability"] == "scenario_grid"
        and r["active"] == raw["model_id"]
        and set(raw["valuations"]) == set(KEYS)
        and env["meaning"].strip()
        and q["limitations"]
        and q["sources"]
    )
    for stamp in ("generated_at", "as_of", "quote_as_of"):
        _observed(env[stamp], now)
    cutoff = resolve_market_data_cutoff(identity["quote_code"], date.max, as_of=now)
    if env["quote_as_of"] != cutoff.effective_end.isoformat():
        raise Rejected("stale_source")
    _check(len(raw["cache_manifest"]) == len(q["sources"]))
    for src, record in zip(q["sources"], raw["cache_manifest"], strict=True):
        _check(
            all(record[k] == src[k] for k in ("url", "sha256", "retrieved_at", "stale"))
        )
        if (
            not src["sha256"]
            or src["stale"] is not False
            or record.get("refresh_failed")
        ):
            raise Rejected("stale_source")
        _observed(src["retrieved_at"], now)
    primary = r["models"][r["active"]]
    _check(primary["snapshot_id"])
    for key, model in r["models"].items():
        _check(
            model["name"].strip()
            and model["version"].strip()
            and model["result_id"]
            and model["snapshot_id"] == primary["snapshot_id"]
            and model["formulas"]
            and set(model["grid"]) == set(model["assumptions"]) == set(KEYS)
        )
        params = model["parameters"]
        keys = {
            p["key"]
            for p in params
            if p["label"].strip() and isinstance(p["unit"], str)
        }
        _check(keys and len(keys) == len(params))
        for values in model["assumptions"].values():
            _check(set(values) == keys)
            for v in values.values():
                _check(number(v) or (isinstance(v, list) and v and all(map(number, v))))
        for case, points in model["grid"].items():
            _check(set(points) == set(ROLES) and model["assumptions"][case])
            for role, point in points.items():
                price, rate = point["price"], point["rate"]
                _check(
                    number(price)
                    and number(rate)
                    and rate == raw["hurdles"][role]
                    and 0 < rate < 1
                )
                if key == r["active"]:
                    row = raw["valuations"][case]
                    _check(
                        price
                        == row[role + "_price_quote"]
                        == row["hurdle_prices_quote"][str(rate)]
                        and row["assumptions"] == model["assumptions"][case]
                    )
    grid = primary["grid"]
    return dict(
        env,
        model=r["active"],
        model_name=primary["name"],
        profile=env["product"],
        hurdle_basis=r["capability"],
        base_assumptions=describe_base(primary),
        inputs={"grid": grid},
        scenarios={k: grid[k]["buy"] for k in KEYS},
        hurdles=grid["base"],
    )


def describe_base(model: dict) -> str:
    def display(value, unit):
        if isinstance(value, list):
            return "→".join(display(v, unit) for v in value)
        return f"{value:.2%}" if unit == "%" else f"{value:g}{unit}"

    base = model["assumptions"]["base"]
    return "基准假设　" + "　".join(
        p["label"] + " " + display(base[p["key"]], p["unit"])
        for p in model["parameters"]
    )


def verify(env: dict, raw: dict, markdown: str, now: datetime) -> dict:
    """Verify original evidence, then expose an independent fund view."""
    if env["schema"] == GRID:
        return _published_grid(env, raw, now)
    symbol, product = env["symbol"], env["product"]
    identity = resolve(symbol, product)
    if product == "reit" and env["schema"] == "xborder.export/1":
        return _conditional_reit(env, raw, markdown, now)
    q = raw["quality"]
    basis = raw["valuation_basis"]
    if (
        raw.get("model_failure")
        or q.get("missing") != []
        or q.get("grade") != "B"
        or q.get("status")
        != ("reference" if basis == "lifecycle_distributions" else "qualified")
        or basis in ("official_nav", "unavailable")
    ):
        raise not_valued()
    sections = {
        line[3:]: n
        for n, line in enumerate(markdown.split("\n"), 1)
        if line.startswith("## ")
    }
    _check(
        identity["symbol"] == symbol
        and identity["currency"] == env["currency"]
        and not {
            "profile_audit",
            "stock",
            "product",
            "schema",
            "etf",
            "reit",
        }.intersection(raw)
        and q["selected_route"] == basis
        and sections == env["artifacts"]["markdown"]["sections"]
        and "\r" not in markdown
        and "覆盖评级 B" in markdown
    )
    if basis != "sg_reit_dpu_nav":
        t = raw["target"]
        _check(
            t["company"] == symbol
            and t["name"] == env["name"]
            and t["current_price"] == env["price"]
            and t["price_currency"] == env["currency"]
            and t["current_price_date"] == env["quote_as_of"]
        )
    if product == "etf":
        _check(
            raw["engine_version"] == env["producer_version"]
            and raw["schema_version"] == 2
            and raw["driver_model"]["profile"] == "etf"
            and raw["etf_metrics"].get("reference", False) is q.get("reference", False)
            and env["name"] in markdown
            and (
                basis == "sti_distribution"
                or raw["etf_metrics"]["fund_code"] == symbol.split(".")[0]
            )
        )
        _observed(raw["generated_at"], now)
    for row in raw.get("cache_manifest", []):
        if row["stale"] is not False or row.get("refresh_failed") or not row["sha256"]:
            raise Rejected("stale_source")
        _observed(row["retrieved_at"], now)
    grid = _index_grid(raw) if basis == "etf_index" else None
    if env["schema"] == SCHEMA:
        f = env
        _check(
            f["market"] == identity["market"]
            and f["valuation_basis"] == basis
            and f["reference"] is q.get("reference", False)
            and f["quality"]["as_of"] == f["as_of"]
            and f["quality"]["reference_basis"] == q.get("reference_basis")
        )
        if f["reference"]:
            limits = q["limitations"] + [
                c["user_text"]
                for c in raw.get("caveats", [])
                if c["code"] in ("A01", "A08") and product == "reit"
            ]
            _check(
                f["as_of"] == q["as_of"]
                and f["quality"]["limitations"] == limits
                and f["quality"]["reject_if"] == q["reject_if"]
                and "reference=true" in markdown
            )
        if grid:
            series = raw["etf_metrics"]["series"]
            _check(
                f["inputs"]["grid"] == grid
                and series == q["evidence"]["series"]
                and all(
                    series[k] == f["inputs"][k]
                    for k in ("index_code", "request_code", "index_currency")
                )
                and series["symbol"] == symbol
                and series["status"] == "verified"
                and series["unit"] == f["unit"]
                and series["years"] == raw["etf_metrics"]["years"]
                and f["hurdles"] == grid["base"]
                and f["scenarios"] == {k: grid[k]["buy"] for k in KEYS}
                and f["as_of"] == q["evidence"]["as_of"]
                and f["quality"]["limitations"][0] == q["evidence"]["summary"]
            )
        elif basis == "sg_reit_dpu_nav":
            _trust(f, raw, markdown)
        else:
            _discount(f, raw, markdown)
        _sources(f, raw, now)
    else:
        _check(grid is not None and not q.get("reference"))
        f = _legacy(env, raw, grid)
    a, b, c = (f["hurdles"][k] for k in ROLES)
    _check(a["rate"] > b["rate"] > c["rate"] and a["price"] < b["price"] < c["price"])
    _observed(f["as_of"], now)
    if f["price"] is None:
        _check(
            f["quote_as_of"] is None
            and f["reference"]
            and "暂停现价比较" in markdown
            and any("暂停现价比较" in s for s in f["quality"]["limitations"])
            and (
                (
                    basis == "partial_holdings"
                    and t["source_notes"].get("quote_unavailable")
                )
                or (
                    basis == "lifecycle_distributions"
                    and raw["inputs"]["quote_status"] == "unavailable"
                    and any(
                        c.get("action") == "omit_comparison" and c["code"] == "A08"
                        for c in raw["caveats"]
                    )
                )
            )
        )
        return f
    _observed(f["quote_as_of"], now)
    cutoff = resolve_market_data_cutoff(identity["quote_code"], date.max, as_of=now)
    if f["quote_as_of"][:10] != cutoff.effective_end.isoformat():
        raise Rejected("stale_source")
    return f


def select(view: dict, args: dict) -> dict:
    f = view["fund"]
    rates = args.get("hurdles")
    hurdles = {k: v for k, v in f["hurdles"].items() if not rates or v["rate"] in rates}
    if rates and len(hurdles) != len(rates):
        exc = Rejected(
            "fund_rate_unsupported",
            message="仅支持基金快照已发布的门槛率，不插值或重算。",
        )
        return {"state": exc.state, "error": exc.error, "trigger_supported": False}
    scenarios = {k: f["scenarios"][k] for k in args.get("scenarios", KEYS)}
    result = dict(f, scenarios=scenarios, hurdles=hurdles)
    if rates and f.get("research"):
        grid = f["inputs"]["grid"]
        result["selected_points"] = {
            case: [grid[case][role] for role in hurdles] for case in scenarios
        }
        result["scenarios"] = {
            case: points[0] for case, points in result["selected_points"].items()
        }
    return dict(view, state="ready", fund=result)


def report_view(key: str, snapshot: dict) -> dict:
    f = snapshot["fund"]
    q = f["quality"]
    unit = f["unit"]

    def points(rows: dict, labels: dict) -> str:
        return "　".join(
            f"{label} {rows[k]['price']:.6f} {unit}（{rows[k]['rate']:.2%}）"
            for k, label in labels.items()
        )

    modes = {
        "scenario_grid": "各情景取 buy 档，门槛取基准情景",
        "discount_only": "三档仅改变折现率",
        "fixed_base": "门槛固定基准现金流，与经营情景分列",
    }
    lines = [
        f"{snapshot['identity']['name']}（{snapshot['identity']['symbol']}）· {f['product'].upper()} · {q['grade']} 级 · reference={str(f['reference']).lower()}",
        f"{f['valuation_basis']} · 依据日 {f['as_of']} · "
        + (
            f"报价 {f['price']} {unit}（{f['quote_as_of']}）"
            if f["price"] is not None
            else "暂停现价比较"
        ),
        q.get("reference_basis"),
        modes[f["hurdle_basis"]],
        "情景　" + points(f["scenarios"], {"low": "低", "base": "中", "high": "高"}),
        "门槛　"
        + points(
            f["hurdles"], {"sensitivity": "敏感性", "buy": "买入", "sell": "卖出"}
        ),
        f["meaning"],
        UNSUPPORTED,
        "限制　" + " ".join(q["limitations"]),
    ]
    comparison = []
    if research := f.get("research"):
        for model in research["models"].values():
            prices = points(
                {k: row["buy"] for k, row in model["grid"].items()},
                {"low": "低", "base": "中", "high": "高"},
            )
            comparison.extend([model["name"] + "　" + prices, describe_base(model)])
        lines.extend(comparison)
    if q.get("reject_if"):
        lines.append("拒算条件　" + "、".join(q["reject_if"]))
    return dict(
        snapshot,
        report_id=key,
        template_version=TEMPLATE,
        as_of=f["as_of"],
        quality=q,
        reference=f["reference"],
        comparison=comparison,
        summary="\n".join(filter(None, lines)),
    )
