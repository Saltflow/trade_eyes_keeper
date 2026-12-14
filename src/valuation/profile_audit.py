"""Read-only cross-checks for the pinned oil_reserves / workbench evidence."""

from __future__ import annotations

from datetime import date, timedelta
from math import isclose
from statistics import median

from . import Rejected
from .profiles import FIELD, PROFILE_MODELS, SCENARIOS, digest

# XBorder 1.6.0 export_profile._records and docs/export-profile-v2.md.
PRICE_RTOL = 1e-14
# The workbench sums per-share PVs, the engine divides the total by shares.
# Allow only their rounding difference (P4a independent reconciliation).
PV_RTOL = 1e-12


def _check(valid: bool) -> None:
    if not valid:
        raise Rejected("override_not_applied")


# These are cross-checks against the pinned 1.6.0 drivers.py formulas only.
# They never set assumptions or supply a missing model value.
# _level_range uses linear interpolation at P20, median and P80.
DEFAULT_QUANTILES = (0.20, 0.80)


def _levels(points: list) -> tuple[float, float, float]:
    values = sorted(float(p["value"]) for p in points)

    def quantile(fraction: float) -> float:
        pos = fraction * (len(values) - 1)
        i = int(pos)
        weight = pos - i
        return values[i] * (1 - weight) + values[min(i + 1, len(values) - 1)] * weight

    low, high = DEFAULT_QUANTILES
    return quantile(low), median(values), quantile(high)


# special_levy_per_bbl, USD/bbl: excess over 65, ceiling, rate, quick deduction.
LEVY_START = 65
LEVY_BRACKETS = (
    (70, 0.20, 0),
    (75, 0.25, 0.25),
    (80, 0.30, 0.75),
    (85, 0.35, 1.5),
    (float("inf"), 0.40, 2.5),
)


def _levy(price: float) -> float:
    if price <= LEVY_START:
        return 0
    for ceiling, rate, deduction in LEVY_BRACKETS:
        if price <= ceiling:
            return (price - LEVY_START) * rate - deduction
    raise Rejected("override_not_applied")


def verify_audit(
    profile: dict, receipt: dict, env: dict, raw: dict, report: str
) -> None:
    try:
        audit = env["profile_audit"]
        _check(digest(audit) == digest(raw["profile_audit"]))
        _check(
            digest(profile)
            == digest(audit["requested"])
            == audit["profile_hash"]
            == receipt["profile_hash"]
        )
        _check(all(w in receipt["warnings"] and w in report for w in audit["warnings"]))
        _check(
            "继承末年油价影响" in audit["warnings"][0]
            and f"配方 SHA-256 `{audit['profile_hash']}`" in report
        )
        bench, model = raw["workbench"], raw["driver_model"]
        recipe = bench["recipe"]
        snapshot = recipe["snapshot"]
        frozen = snapshot["data"]["bundle"]["fields"]
        panel = raw["industry"]
        years = raw["forecast_years"]
        _check(
            audit["model_version"]
            == env["stock"]["model_version"]
            == recipe["model_version"]
            == PROFILE_MODELS[env["producer_version"]]
            and recipe["model_id"] == panel["profile"] == model["profile"] == "oil_gas"
            and not panel.get("profile_conflict")
            and model["status"] == "ok"
            and raw["valuation_basis"] in ("model", "unavailable")
            and digest(recipe) == bench["result_id"]
            and digest(snapshot["data"]) == snapshot["id"]
            and frozen["industry"] == panel
            and frozen["target"]["fields"]["company"]["fields"]["key"] == env["symbol"]
            and snapshot["data"]["forecast_years"] == years > 0
            and recipe["hurdles"] == env["hurdles"]["grid"]
        )
        _check(
            set(model["projections"])
            == set(model["scenarios"])
            == set(recipe["parameters"])
            == set(SCENARIOS)
        )
        _check(
            (
                not raw["valuations"]
                and raw["model_failure"]
                and raw["valuation_basis"] == "unavailable"
            )
            or (
                set(raw["valuations"]) == set(SCENARIOS)
                and raw["valuation_basis"] == "model"
            )
        )

        tier = panel["tier2"]
        ((index, metric),) = [
            (i, m) for i, m in enumerate(tier["metrics"]) if m["key"] == FIELD
        ]
        points = metric["points"]
        point = points[-1]
        anchor = point["value"]
        data = tier["oil_disclosures"]
        _check(
            metric["unit"] == "USD/bbl"
            and metric["latest"] == anchor > 0
            and point["source"].strip()
            and point["period"].strip()
            and data["sources"]["quarterly"].strip()
            and data["oil_price"] > 0
        )
        target = profile["overrides"][0]["value"]
        factor = target / anchor
        _check(
            model["overrides"] == [f"{s}.price_factor={factor:g}" for s in SCENARIOS]
        )
        records = audit["effective_overrides"]
        _check(len(records) == len(SCENARIOS) * years)
        ref = f"/industry/tier2/metrics/{index}/points/{len(points) - 1}"
        levels = _levels(points)
        before = []
        for n, name in enumerate(SCENARIOS):
            rows = records[n * years : (n + 1) * years]
            default = bench["defaults"][name]["price_factor"] * anchor
            _check(bench["defaults"][name]["price_factor"] == levels[n] / anchor)
            before.append(f"{name} {default:g}")
            for entry in rows:
                _check(
                    entry["scenario"] == name
                    and entry["anchor_ref"] == ref
                    and entry["anchor_source"] == point["source"]
                    and entry["anchor_period"] == point["period"]
                    and entry["anchor_value"] == anchor
                    and entry["cash_reference_price"] == data["oil_price"]
                    and entry["original_value"] == default
                    and entry["requested_value"] == target
                    and entry["conversion_factor"] == factor
                    and entry["effective_value"] == anchor * factor
                    and isclose(entry["effective_value"], target, rel_tol=PRICE_RTOL)
                )
            _verify_path(raw, name, rows, data, factor)
        _check(
            f"{records[0]['period_start']} 至 {records[-1]['period_end']}，"
            f"默认实现油价（USD/bbl）为 {'、'.join(before)}，三情景均改为 {target} USD/bbl。"
            f"按 {point['period']} 披露的实现油价 {anchor} 折算系数 {factor}。"
            f"现金桥比较价 {data['oil_price']}，" in report
        )
    except (
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        ValueError,
        ArithmeticError,
    ):
        raise Rejected("override_not_applied") from None


def _verify_path(raw: dict, name: str, rows: list, data: dict, factor: float) -> None:
    model, bench = raw["driver_model"], raw["workbench"]
    projection = model["projections"][name]
    bridge = projection["bridge"]
    oil = bridge["oil_reserves"]
    params = dict(bench["defaults"][name], price_factor=factor)
    _check(
        params
        == bench["recipe"]["parameters"][name]
        == projection["assumptions"]
        == model["scenarios"][name]["drivers"]
        and projection["cash_flow_basis"] == "fcff"
        and projection["terminal_mode"] == "exhaustible"
        and oil["source_data"] == data
        and oil["rows"] == bridge["operating_path"]
    )
    paths = [bridge["operating_path"], bridge["parameter_path"], projection["years"]]
    valuation = raw["valuations"].get(name)
    if raw["valuations"]:
        trace = bench["traces"][name]
        _check(
            valuation["assumptions"] == params
            and valuation["terminal_mode"] == trace["terminal_mode"] == "exhaustible"
            and valuation["cash_flow_basis"] == trace["basis"] == "fcff"
            and valuation["hurdle_prices_quote"] == bench["prices"][name]
            and valuation["fx_current"] == trace["fx"]
            and valuation["net_debt"] == projection["net_debt"]
            and trace["net_cash_per_share"] == -valuation["net_debt"] / oil["shares"]
        )
        paths.extend([valuation["years"], trace["years"]])
    start = date.fromisoformat(raw["target"]["current_price_date"]) + timedelta(days=1)
    for i, (entry, row, inputs, cash, *outputs) in enumerate(
        zip(rows, *paths, strict=True)
    ):
        end = date(start.year, 12, 31)
        annual = {
            k: v[min(i, len(v) - 1)] if isinstance(v, list) else v
            for k, v in params.items()
        }
        _check(
            entry["raw_ref"]
            == f"/driver_model/projections/{name}/bridge/operating_path/{i}"
            and entry["period_start"] == row["period_start"] == str(start)
            and entry["period_end"] == row["period_end"] == str(end)
            and inputs == dict(year=start.year, **annual)
            and row["year"] == start.year
            and row["price"] == entry["effective_value"]
        )
        _verify_cash(data, oil, row, inputs)
        for year in [cash, *outputs[:1]]:
            _check(
                year["year"] == start.year
                and year["fcf"] == row["fcf"]
                and year["net_income"] == row["net_income"]
                and year["shares"] == oil["shares"]
            )
        if outputs:
            step = outputs[1]
            _check(
                step["inputs"] == inputs
                and step["calculation"] == row
                and step["cash_per_share"] == row["fcf"] / oil["shares"]
                and step["discount_years"] == row["discount_years"]
            )
            for rate in valuation["hurdle_prices"]:
                _check(
                    step["pv"][rate]
                    == step["cash_per_share"]
                    / (1 + float(rate)) ** row["discount_years"]
                )
        start = end + timedelta(days=1)
    last = oil["rows"][-1]
    _check(
        oil["tail_capacity_mmboe"] == last["annual_target_mmboe"]
        and last["upstream_cash"]
        == last["production"] * oil["tail_unit_cash_cny_boe"] * 1e6
    )
    if valuation:
        for rate, price in valuation["hurdle_prices"].items():
            if price is not None:
                pv = sum(step["pv"][rate] for step in trace["years"])
                _check(
                    isclose(
                        pv + trace["terminal_pv"][rate] + trace["net_cash_per_share"],
                        price,
                        rel_tol=PV_RTOL,
                    )
                )


def _verify_cash(data: dict, oil: dict, row: dict, inputs: dict) -> None:
    """Reconcile project_oil's reported bridge (million CNY) to its CNY outputs."""
    ref = data["oil_price"]
    segments = data.get("segment_profit_mm")
    exposure = (
        data["oil_mmbbl"] * ref * data["usd_cny"]
        if segments
        else data["oil_revenue_mm"]
    )
    _check(exposure > 0 and row["oil_delta"] == exposure * (row["price"] / ref - 1))
    _check(
        row["levy_delta"]
        == data["domestic_oil_mmbbl"]
        * data["usd_cny"]
        * (_levy(row["price"]) - _levy(ref))
    )
    upstream = segments["upstream"] / sum(segments.values()) if segments else 1.0
    parent = data["owner_profit_mm"] / data["group_profit_mm"]
    delta = row["oil_delta"] + row["gas_delta"] - row["cost_delta"] - row["levy_delta"]
    profit = data["owner_profit_mm"]
    unit = (
        profit * upstream + delta * (1 - inputs["incremental_tax_rate"]) * parent
    ) / data["production_mmboe"]
    other = (
        profit
        * (1 - upstream)
        * inputs.get("other_cash_scale", 1)
        * (row["elapsed_period_days"] / oil["observed_days"])
    )
    production = data["production_mmboe"]
    if "expensed_exploration_mm" in data:
        exploration = (
            (data["expensed_exploration_mm"] - data["noncash_dry_holes_mm"])
            * data["group_profit_mm"]
            / data["pretax_profit_mm"]
        )
    else:
        exploration = (
            data["cash_capex_mm"]
            * data["exploration_spend_mm"]
            / data["total_accrued_capex_mm"]
        )
    conv = inputs["fcf_conversion"]
    upstream_cash = row["production"] * (
        unit * conv + exploration * parent / production
    )
    replacement = row["reserve_additions"] * inputs["finding_cost_cny_boe"] * parent
    _check(
        row["net_income"] == (unit * row["production"] + other) * 1e6
        and row["fcf_conversion"] == conv
        and row["upstream_cash"] == upstream_cash * 1e6
        and row["other_cash"] == other * conv * 1e6
        and row["replacement_cost"] == replacement * 1e6
        and row["fcf"] == (upstream_cash + other * conv - replacement) * 1e6
    )
