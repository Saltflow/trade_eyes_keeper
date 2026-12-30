"""Render the admitted XBorder workbench. Never infer parameters from prices."""

LABELS = {"low": "悲观", "base": "基准", "high": "乐观"}
LOGIC = {
    "insurance_sotp": "财险、寿险和健康险利润按持股比例归属，加集团对账差额。留存按同等盈利能力再投资，折现股息，未模拟偿付能力约束。",
    "bank": "净息差与资本约束后的资产规模决定盈利，调整信用减值后按派息率分红，折现股息及期后价值。",
    "insurance": "期初权益乘集团ROE估算利润，折现分红及稳态可分配现金。未模拟偿付能力约束。",
    "statement": "收入乘净利率估算利润，扣除新增利润所需再投资，资金不足时先动用储备再增发，按摊薄后每股可分配现金折现。",
}
FIRST_PERIOD = {
    "coal": {
        "price": "自产煤价（元/吨）",
        "production_tonnes": "采量（吨）",
        "utilization": "利用率",
    },
    "oil_gas": {
        "price": "油价（美元/桶）",
        "gas_price": "气价（美元/千立方英尺）",
        "cost": "成本（美元/桶油当量）",
        "annual_target_mmboe": "年目标（百万桶油当量）",
    },
}


def _value(value, spec):
    if isinstance(value, list):
        return "→".join(_value(v, spec) for v in value)
    if type(value) not in (int, float):
        return "—"
    display = spec.get("display")
    if display:
        return f"{(value + display.get('offset', 0)) * display['scale']:,.2f}"
    return (
        f"{value:.2%}"
        if spec.get("unit") == "%"
        else f"{value:,.4f}".rstrip("0").rstrip(".")
    )


def snapshot_brief(bundle, stock):
    """Optional presentation metadata must not invalidate a verified price."""
    try:
        return _extract(bundle, stock)
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError):
        return {"logic": "快照中的模型说明或场景参数格式异常"}


def _extract(bundle, stock):
    """Keep only display fields, never the full replay recipe or evidence."""
    bench = bundle.get("workbench") or {}
    model = bench.get("model") or {}
    recipe = bench.get("recipe") or {}
    profile = stock["profile"]
    if not stock["scenarios"]:
        return {
            "reason": next(
                (
                    entry["user_text"]
                    for entry in bundle.get("caveats", [])
                    if entry.get("action") == "pause_valuation"
                    and entry.get("user_text")
                ),
                "",
            )
        }
    if (
        recipe.get("model_id", profile) != profile
        or model.get("id", profile) != profile
    ):
        return {}
    card = bench.get("business") or {}
    logic = (
        LOGIC.get(profile)
        or card.get("description")
        or "。".join(model.get("formulas", []))
    )
    if profile == "insurance_sotp":
        base = (bench.get("traces") or {}).get("base") or {}
        if base.get("terminal_mode") == "finite_explicit_zero" and base.get("years"):
            logic += f"只计{len(base['years'])}年股息，终值为零。"
    cases = {}
    for key in stock["scenarios"]:
        note = (card.get("scenarios") or {}).get(key)
        drivers = (recipe.get("parameters") or {}).get(key) or {}
        fields = {}
        if not note or profile in (*LOGIC, "nuclear", "nuclear_platform"):
            for spec in model.get("parameters", []):
                name = spec["key"]
                if name not in drivers:
                    continue
                display = spec.get("display") or spec
                unit = display.get("unit", "").replace(
                    "财报币", stock.get("financial_currency") or "财报币"
                )
                label = display["label"] + (
                    f"（{unit}）" if unit and unit != "%" else ""
                )
                if name == "asset_growth":
                    label += "（约束前）"
                if profile == "statement" and name in ("revenue_growth", "net_margin"):
                    label += (
                        "（逐年）" if isinstance(drivers[name], list) else "（目标）"
                    )
                fields[label] = _value(drivers[name], spec)
        years = (bench.get("traces", {}).get(key) or {}).get("years") or []
        first = years[0] if years else {}
        calc = first.get("calculation") or {}
        if not note:
            for name, label in FIRST_PERIOD.get(profile, {}).items():
                if calc.get(name) is not None:
                    fields["首期" + label] = _value(
                        calc[name], {"unit": "%" if name == "utilization" else ""}
                    )
        if profile == "insurance_sotp" and fields and calc.get("roe") is not None:
            fields["首年集团 ROE"] = f"{calc['roe']:.2%}"
            if first.get("cash_per_share") is not None:
                fields[f"首年股息（{stock['financial_currency']}/股）"] = (
                    f"{first['cash_per_share']:.4f}"
                )
            note = None
        if profile == "bank":
            constraint = calc.get("capital_constraint") or {}
            if "effective_growth" in constraint:
                fields["首期实际采用资产增速"] = f"{constraint['effective_growth']:.2%}"
        if deposits := (first.get("inputs") or {}).get("deposits"):
            note = "、".join(
                f"{d['id']}首期计划开采 {d['production_tonnes']:,} {d['unit_label']}，"
                f"单位现金贡献 {d['coal_cash_per_tonne']:.5g} {stock['financial_currency']}/股"
                for d in deposits
            )
        # The execution store sorts JSON keys. Keep the model's display order.
        cases[key] = {"fields": list(fields.items()), "note": note}
    parameters = recipe.get("parameters") or {}
    low, base = parameters.get("low"), parameters.get("base")
    contrast = None
    plans = recipe.get("project_inputs") or {}
    if (
        low
        and base
        and low.keys() == base.keys()
        and plans.get("low") == plans.get("base")
    ):
        changed = [k for k, value in low.items() if base[k] != value]
        if len(changed) == 1:
            for spec in model.get("parameters", []):
                if spec["key"] == changed[0]:
                    label = (spec.get("display") or spec)["label"]
                    contrast = f"悲观与基准的经营参数中，只有{label}不同。"
    return {"logic": logic, "cases": cases, "contrast": contrast}


def stock_lines(item):
    cases = item["scenarios"]
    keys = list(cases)
    brief = item.get("brief") or {}
    rows = []
    price = item.get("price")
    if price is not None:
        rows.append(f"现价 {price:,.2f} {item['currency']}/股")
    rows.append("估值逻辑 · " + (brief.get("logic") or "该快照未提供模型说明"))
    fields = [cases[k].get("assumptions", {}) for k in keys]
    labels = dict.fromkeys(label for case in fields for label in case)
    notes = [cases[k].get("business_case") for k in keys]
    for k, note in zip(keys, notes):
        if note:
            rows.append(f"{LABELS[k]} · {note}")
    if not labels and not any(notes):
        rows.append("该快照未提供核心假设。")
    if not keys:
        return rows
    rows.append("|核心假设与估值|" + "|".join(LABELS[k] for k in keys) + "|")
    rows.append("|" + "---|" * (len(keys) + 1))
    for label in labels:
        rows.append(f"|{label}|" + "|".join(f.get(label, "—") for f in fields) + "|")
    grids = [cases[k]["hurdle_prices_quote"] for k in keys]
    for rate in sorted(set().union(*grids), key=float):
        prices = [
            "—" if grid.get(rate) is None else f"{grid[rate]:,.2f}" for grid in grids
        ]
        rows.append(
            f"|{float(rate) * 100:g}% 折现（{item['currency']}/股）|"
            + "|".join(prices)
            + "|"
        )
    implied = cases.get("base", {}).get("implied_discount_rate")
    if price is not None and implied is not None:
        rows.append(f"基准假设下，现价隐含折现率 {implied:.2%}。")
    if brief.get("contrast"):
        rows.append(brief["contrast"])
    return rows


def card_elements(text):
    """Use native Feishu tables, preserving the full text in conversation history."""
    from ..notification.feishu_notifier import _build_native_table

    elements = []
    parts = text.split("\n|核心假设与估值|")
    elements.append({"tag": "markdown", "content": parts[0]})
    for part in parts[1:]:
        lines = part.splitlines()
        if len(lines) < 3:
            return [{"tag": "markdown", "content": text}]
        labels = ["核心假设与估值", *lines[0].rstrip("|").split("|")]
        columns = [
            (f"c{i}", label, "right" if i else "left", "text")
            for i, label in enumerate(labels)
        ]
        rows = []
        for line in lines[2:]:
            if not line.startswith("|") or not line.endswith("|"):
                break
            rows.append({f"c{i}": cell for i, cell in enumerate(line[1:-1].split("|"))})
        if not rows or any(len(row) != len(labels) for row in rows):
            return [{"tag": "markdown", "content": text}]
        elements.append(_build_native_table(columns, rows))
        tail = "\n".join(lines[2 + len(rows) :]).strip()
        if tail:
            elements.append({"tag": "markdown", "content": tail})
    return elements
