"""The only projection from validated XBorder bytes to presentation data."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from zoneinfo import ZoneInfo

from .snapshots import select

TEMPLATE = "tek.stock.research/2"
SCENARIOS = {"low": "悲观", "base": "基准", "high": "乐观"}
ROLES = {"sell": "卖出", "buy": "买入", "sensitivity": "敏感性"}
LABELS = {
    "roe": "ROE",
    "payout": "派息率",
    "perpetual_growth": "永续增长",
    "reinvestment_roe": "再投资 ROE",
    "growth": "增长率",
    "revenue_growth": "收入增长",
}
MISSING = "—"


def number(x, percent: bool = False) -> str:
    if type(x) not in (int, float):
        return MISSING
    return f"{x:.2%}" if percent else f"{x:,.2f}"


def rate(x) -> str:
    return f"{(Decimal(str(x)) * 100).normalize():f}%" if x is not None else MISSING


def composition_points(composition: dict, valuation: dict, currency: str) -> list:
    """Use XBorder's published reconciliation and tolerance, never an inferred residual."""
    parts = composition.get("parts")
    if (
        composition.get("available") is not True
        or composition.get("reconciled") is not True
        or composition.get("currency") != currency
        or composition.get("scenario") != "base"
        or not parts
        or any(
            type(composition.get(k)) not in (int, float)
            for k in ("rate", "total", "reported_total", "tolerance", "difference")
        )
        or any(type(p.get("value")) not in (int, float) for p in parts)
    ):
        return []
    reported = next(
        (
            v
            for k, v in valuation.get("hurdle_prices", {}).items()
            if Decimal(k) == Decimal(str(composition["rate"]))
        ),
        None,
    )
    total = sum(p["value"] for p in parts)
    if (
        reported != composition["reported_total"]
        or total != composition["total"]
        or total - reported != composition["difference"]
        or abs(total - reported) > composition["tolerance"]
    ):
        return []
    return [[p["label"], p["value"]] for p in parts] + [["分项合计", total]]


def build_view(
    report_id: str, snapshot: dict, envelope: dict, bundle: dict, markdown: str
) -> dict:
    e, j = envelope, bundle
    s = e["stock"]
    item = select(snapshot, {})
    scenarios = item["scenarios"]
    refused = item["state"] == "unvalued"
    h = e["hurdles"]
    currency = e["currency"]
    unit = currency + " / 股"
    fin = s["financial_currency"] + " / 股"
    quote = e["quote_as_of"] or "缺失"
    generated = s["generated_at"]
    driver = j["driver_model"]
    quality = j["quality"]
    charts = j["charts"]
    default = h.get("buy")
    composition = charts.get("composition") or {}
    waterfall = (
        composition_points(
            composition, j["valuations"].get("base", {}), s["financial_currency"]
        )
        if "base" in scenarios
        else []
    )
    limits = [x["user_text"] for x in e["caveats"]]
    risks = [*s["risks"], *s["model_failure"], *limits, *item["gaps"]]
    for entry in s["scenarios"].values():
        risks.extend(entry["warnings"])
    risks = list(dict.fromkeys(t.replace("**", "") for t in risks if t))
    panels = []

    def panel(
        key,
        title,
        units,
        period,
        paths,
        note,
        headers=(),
        rows=(),
        points=(),
        gap="",
        **extra,
    ):
        panels.append(
            dict(
                key=key,
                title=title,
                unit=units,
                period=period,
                source_paths=paths.split(),
                explanation=note,
                headers=headers,
                rows=rows,
                series=points,
                missing_reason=gap or None,
                status=("partial" if rows or points else "missing")
                if gap
                else "available",
                **extra,
            )
        )

    def price(name, r):
        for key, v in scenarios.get(name, {}).get("hurdle_prices_quote", {}).items():
            if r is not None and Decimal(key) == Decimal(str(r)):
                return v
        return None

    rates = list(h["grid"])
    # §4.1 asks for these display columns even when the producer omitted a rate.
    rates = sorted({*rates, 0.05, 0.07, 0.09})
    cells = [(k, r, price(k, r)) for k in SCENARIOS for r in rates]
    base = [v for k, r, v in cells if k == "base" and v is not None]
    level = price("base", default)
    basis = charts["semantics"].get("label") or s["value_kind"]
    warning = next(iter(limits), quality.get("summary") or "估值取决于模型假设。")
    source = next((c for c in e["caveats"] if c.get("code") == "US_CLOSE"), None)
    if source and not refused:
        bridge = (driver.get("projections") or {}).get("base", {}).get("bridge") or {}
        if (
            driver["profile"] == "statement"
            and bridge.get("revenue_growth") is not None
        ):
            warning += (
                f" 基准情景假设收入增速过渡至 {number(bridge['revenue_growth'], True)}，"
                "这一假设会影响终值，并非公司指引。"
            )
        warning += " " + source["user_text"]
    if str(driver["profile"]).startswith("insurance") and not waterfall:
        warning += " 缺少可核对的保险分部价值。"
    if refused:
        warning = "无法估值 · " + next(iter(s["model_failure"]), warning)
    span = f"{number(min(base))} – {number(max(base))}" if len(base) > 1 else "区间不足"
    compare = (
        ("高于" if e["price"] > level else "低于" if e["price"] < level else "等于")
        if level is not None
        else None
    )
    headline = (
        f"按 {rate(default)} 的要求年回报率折现，基准情景对应 {number(level)} {unit}，"
        f"市场报价{compare}该值。"
        + (f"基准情景各折现率对应 {span} {unit}。" if len(base) > 1 else "")
        if compare
        else "无法估值，仅供资料查阅。"
        if refused
        else "模型默认档缺失，无法比较报价。"
    )
    zone = {"A": "北京时间", "HK": "香港时间", "US": "纽约时间"}[
        item["identity"]["market"]
    ]
    venue = {
        "SS": "上交所 A 股",
        "SZ": "深交所 A 股",
        "BJ": "北交所 A 股",
        "HK": "港股",
    }.get(e["symbol"].split(".")[-1], "美股")
    title = f"{e['name']}  {e['symbol']} · {venue}"
    profile = e.get("profile_audit")
    if profile:
        override = profile["requested"]["overrides"][0]
        title += f" · 实现油价 {override['value']} USD/bbl（用户假设）"
        risks.extend(profile["warnings"])
    valuation_date = (charts.get("windows") or {}).get("valuation_date")
    stamp = f"报价 {quote}（{zone}） · 估值基准 {valuation_date or '未披露'} · 生成 {generated}"
    panel(
        "overview",
        "估值摘要",
        unit,
        stamp,
        "E.price E.quote_as_of E.currency E.stock.valuation_basis J.charts.windows",
        headline,
        points=[["报价", e["price"]]] if e["price"] is not None else [],
        gap=warning if refused else ("" if valuation_date else "未披露估值基准日期。"),
        basis=("模型估值" if s["valuation_basis"] == "model" else s["valuation_basis"])
        + " · "
        + basis,
        price=number(e["price"]),
        warning=warning,
        risk_topics=[
            risk.split("**", 2)[1]
            for risk in s["risks"]
            if risk.startswith("**") and "**：" in risk
        ],
        reporting_currency=s["financial_currency"],
    )
    gap = "无法估值，未提供可比较的模型结果。" if refused else ""
    dots = [
        [label, price(k, default), k]
        for k, label in SCENARIOS.items()
        if price(k, default) is not None
    ]
    panel(
        "scenario",
        f"情景估值 · 折现率 {rate(default)}",
        unit,
        quote,
        "E.stock.scenarios E.hurdles.buy E.price",
        "虚线为同日市价。各点均采用模型买入档的折现率，差异来自情景假设。"
        if dots
        else "没有可比较的默认档价格。",
        points=dots,
        gap=gap
        or (
            "缺少部分情景或默认档，仅列有效点。" if len(dots) != len(SCENARIOS) else ""
        ),
        reference=e["price"],
    )
    labels = [
        rate(r) + " " + " / ".join(v for k, v in ROLES.items() if h.get(k) == r)
        for r in rates
    ]
    panel(
        "hurdles",
        "不同要求年回报率下的每股价值",
        unit,
        quote,
        "E.hurdles E.stock.scenarios.*.hurdle_prices_quote E.price",
        "同一情景内仅改变折现率。虚线为市场报价，未披露的档位不插值。"
        if scenarios
        else "模型未给出可比价格。",
        ["情景", *labels] if scenarios else [],
        [
            [label, *[number(price(k, r)) for r in rates]]
            for k, label in SCENARIOS.items()
        ]
        if scenarios
        else [],
        [[rate(r) + "  " + SCENARIOS[k], v, k] for k, r, v in cells if v is not None],
        gap
        or ("部分情景或回报率缺档。" if any(v is None for k, r, v in cells) else ""),
        reference=e["price"],
    )

    assumptions = j.get("assumptions") or {}
    projections = driver.get("projections") or {}
    drivers = {}
    for k in scenarios:
        params = {
            **(assumptions.get(k) or {}),
            **driver.get("scenarios", {}).get(k, {}).get("drivers", {}),
            **projections.get(k, {}).get("assumptions", {}),
        }
        drivers[k] = {a: b for a, b in params.items() if type(b) in (float, int)}
    keys = list(dict.fromkeys(key for params in drivers.values() for key in params))
    rows = [
        [
            LABELS.get(key, key),
            *[number(drivers.get(k, {}).get(key), key in LABELS) for k in SCENARIOS],
        ]
        for key in keys
    ]
    notes = list((assumptions.get("rationale") or {}).values()) if not refused else []
    notes.extend(
        t.replace("**", "")
        for t in markdown.splitlines()
        if not refused and t.startswith(("**价格纪律的解释**", "**业务**"))
    )
    if profile:
        effective = profile["effective_overrides"]
        first = effective[0]
        notes.insert(
            0,
            f"三情景 {first['period_start']} 至 {effective[-1]['period_end']}，"
            f"实现油价 {first['requested_value']} USD/bbl，披露锚 {first['anchor_value']}，"
            f"换算系数 {first['conversion_factor']}。" + profile["warnings"][0],
        )
    notes.append("明确覆盖项 · " + (str(driver.get("overrides") or "未列出")))
    panel(
        "drivers",
        "核心假设与经营驱动",
        "模型假设 · % 或原单位",
        generated,
        "J.assumptions J.driver_model.scenarios J.driver_model.projections report.md",
        (driver.get("profile_label") or driver["profile"])
        + " · 预测参数不代表公司指引。",
        ["驱动项", *SCENARIOS.values()],
        rows,
        gap=gap or ("" if rows else "未披露结构化参数。"),
        notes=notes,
    )

    sensitivity = (
        []
        if refused or "base" not in scenarios
        else [
            [str(row.get("change") or row.get("driver")), row["price_quote"]]
            for row in j.get("sensitivity") or []
            if type(row.get("price_quote")) in (int, float)
        ]
    )
    panel(
        "sensitivity",
        "单变量敏感性",
        unit,
        generated,
        "J.sensitivity[].price_quote J.sensitivity[].change",
        "条长为变更后的每股价值。pp 表示百分点，未推算联合冲击。"
        if sensitivity
        else "本包未提供可画出的单变量结果。",
        points=sensitivity,
        gap=gap or ("" if sensitivity else "未提供报价币种的敏感性试算。"),
    )

    proj = projections.get("base", {}) if "base" in scenarios else {}
    years = (
        proj.get("years")
        or (j["valuations"].get("base", {}).get("years") if "base" in scenarios else [])
        or []
    )
    rows = [
        [x["year"], *[number(x.get(a)) for a in ("eps", "dps", "bvps")]]
        for x in years
        if x.get("year") and any(x.get(a) is not None for a in ("eps", "dps", "bvps"))
    ]
    flows = [
        [str(x["year"]), x["dps"]]
        for x in years
        if x.get("year") and type(x.get("dps")) in (float, int)
    ]
    mode = scenarios.get("base", {})
    terminal = mode.get("terminal_mode")
    reason = (
        composition.get("reason")
        or composition.get("note")
        or "未核得分项与总值勾稽关系，不展示分部瀑布图。"
    )
    basis = mode.get("cash_flow_basis") or MISSING
    cash_label = {
        "fcfe": "股权自由现金流", "dps": "每股股息", "fcff": "企业自由现金流"
    }.get(basis, basis)
    terminal_label = {"equity_reinvestment": "股权再投资"}.get(terminal, terminal or MISSING)
    bridge_note = f"现金流口径 {cash_label} · 终值模式 {terminal_label}。"
    if waterfall:
        bridge_note += (
            f"基准情景按 {rate(composition['rate'])} 折现，"
            f"报告值为 {number(composition['reported_total'])} {fin}。"
        )
    elif flows:
        bridge_note += "图列逐年每股股息，金额尚未折现。"
        if basis in ("fcfe", "fcff"):
            bridge_note += "股息图仅说明分配路径，估值使用上述自由现金流。"
    else:
        bridge_note += "未披露完整的逐年每股股息。"
    panel(
        "bridge",
        "基准价值构成" if waterfall else "价值来源与基准分红路径",
        fin,
        generated,
        "J.driver_model.projections.base J.valuations.base J.charts.composition",
        bridge_note,
        ["预测年", "每股盈利", "每股股息", "每股净资产"],
        rows,
        waterfall or flows,
        gap or ("" if waterfall else reason),
        waterfall=bool(waterfall),
        notes=[
            t for t in s["scenarios"].get("base", {}).get("warnings", []) if "终值" in t
        ][:2]
        if not refused
        else [],
    )
    target = j["target_metrics"]
    peers = [
        p
        for p in j.get("peer_metrics") or []
        if p.get("key")
        and p["key"] != target["key"]
        and p.get("as_of")
        and type(p.get("current_pb")) in (float, int)
    ]
    metrics = [target, *peers]
    rows = [
        [
            x.get("name") or x["key"],
            x.get("as_of") or MISSING,
            number(x.get("current_pb")),
            number(x.get("avg_roe"), True),
            str(x.get("years") or MISSING),
            number(x.get("latest_bvps")) + " " + str(x.get("currency") or ""),
        ]
        for x in metrics
    ]
    panel(
        "peers",
        "同行比较",
        "PB 倍 · ROE % · BVPS 原币",
        quote,
        "J.target_metrics J.peer_metrics J.selection_notes",
        f"有效同行 {len(peers)} 家，按各自报价日列示。ROE 为披露窗口均值，每股净资产未换汇。",
        ["公司", "报价日", "PB", "ROE", "年数", "BVPS"],
        rows,
        [
            [p.get("name") or p["key"], p["current_pb"]]
            for p in metrics
            if p.get("current_pb") is not None
        ]
        if peers
        else [],
        "" if peers else "无有效同行样本，无法判断相对溢价。",
        notes=[
            t
            for t in j.get("selection_notes", [])
            if "http" not in t and "加载失败" not in t
        ][-2:],
    )

    market = j["target"].get("market") or []
    dates = [x["period_end"] for x in market if x.get("period_end")]
    period = f"{min(dates)} 至 {max(dates)}" if dates else "期间未披露"
    returns = [
        [label, s[k]]
        for k, label in (
            ("tsr", "含息 TSR"),
            ("price_return", "价格回报"),
            ("dividend_contribution", "股息贡献"),
        )
        if s.get(k) is not None
    ]
    panel(
        "returns",
        "历史股东回报",
        "年化 %",
        period,
        "E.stock.tsr E.stock.price_return E.stock.dividend_contribution J.target.market",
        "含息 TSR 与未复权价格回报口径不同，分项不可简单相加。",
        ["指标", "年化"],
        [[label, number(v, True)] for label, v in returns],
        returns if dates else [],
        "" if dates and len(returns) == 3 else "回报分项或观察期间不完整。",
        percent=True,
    )
    panel(
        "risks",
        "风险与不可估部分",
        "披露",
        generated,
        "E.caveats E.stock.risks E.stock.model_failure E.stock.scenarios.*.warnings J.quality",
        f"数据质量 {quality.get('grade', MISSING)} · {quality.get('summary') or quality['status']}。缺项限制可比性，不能视作零。",
        notes=risks,
    )
    recipe = j.get("workbench", {}).get("recipe", {})
    audit = [
        ["快照", item["snapshot_id"]],
        ["报告", report_id],
        ["模板", TEMPLATE],
        ["引擎", e["producer_version"]],
        ["模型", s.get("model_version") or "未披露"],
        ["配方", recipe.get("model_id") or "未披露"],
        ["模型指纹", item["model_fingerprint"]],
        ["envelope.json", item["envelope_sha256"]],
        *[[a["path"], a["sha256"]] for a in e["artifacts"].values()],
    ]
    if profile:
        audit.extend(
            [["配方编号", item["profile_id"]], ["配方摘要", profile["profile_hash"]]]
        )
    audit.append(
        [
            "北京时间",
            datetime.fromisoformat(item["published_at"])
            .astimezone(ZoneInfo("Asia/Shanghai"))
            .isoformat(),
        ]
    )
    panel(
        "audit",
        "证据与版本",
        "SHA-256",
        item["published_at"],
        "E.sources E.artifacts J.workbench.recipe report.md",
        "E 为 envelope.json，J 为 bundle.json。接收和来源时间保留原时区，链接仅作文本记录。",
        ["项目", "编号或输入摘要"],
        audit,
        sources=[[x["retrieved_at"], x["url"], x["sha256"]] for x in e["sources"]],
    )
    return {
        "report_id": report_id,
        "markdown": markdown,
        "override": notes[0] if profile else "",
        "snapshot_id": item["snapshot_id"],
        "identity": item["identity"],
        "as_of": quote,
        "currency": currency,
        "panels": panels,
        "disclosures": risks,
        "artifacts": [],
        "template_version": TEMPLATE,
        "title": title,
        "unvalued": refused,
        "summary": f"{title}\n{stamp}\n报价 {number(e['price'])} {currency} · {headline}\n{warning}",
    }
