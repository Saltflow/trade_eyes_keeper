"""One validated XBorder snapshot, two layouts for reading and verification."""

from __future__ import annotations

import base64
import re
from html import escape
from io import BytesIO
from pathlib import Path
from string import Template

from PIL import Image

from . import charts
from .report_view import rate
from .research_text import article, inline, roe_series, unpack

TEMPLATE_PATH = Path(__file__).parents[1] / "templates/valuation_report.html"
FUND_TEMPLATE = "tek.fund.research/1"


def illustrate_fund(view: dict) -> None:
    f = view["fund"]
    view["title"] = view["identity"]["name"]
    view["template_version"] = FUND_TEMPLATE
    view["unvalued"] = False
    unit = f["unit"].replace("/trust_unit", "/信托单位")
    q = f["quality"]
    view["panels"] = [
        {
            "key": "overview",
            "unit": unit,
            "price": str(f["price"]),
            "basis": f.get("model_name")
            or {
                "etf_index": "跟踪指数现金流",
                "etf_holdings": "持仓穿透",
                "partial_holdings": "部分持仓穿透",
                "sti_distribution": "指数分派",
                "lifecycle_distributions": "生命周期分派",
                "sg_reit_dpu_nav": "单位分派与净资产",
            }.get(f["valuation_basis"], f["valuation_basis"]),
            "period": f"报价 {f['quote_as_of']}　 · 　依据日 {f['as_of']}",
            "explanation": f["meaning"],
            "warning": "　".join(
                filter(
                    None,
                    [
                        f"覆盖评级 {q['grade']}",
                        q.get("reference_basis"),
                        *q["limitations"],
                    ],
                )
            ),
        }
    ]
    for key, title, series, names, note in (
        (
            "scenario",
            "三档估值与折现率",
            f["scenarios"],
            {"low": "低", "base": "中", "high": "高"},
            {
                "scenario_grid": "各情景取各自买入档。",
                "discount_only": "仅折现率不同，现金流假设相同。",
                "fixed_base": "经营情景与固定基准现金流的门槛分列。",
            }[f["hurdle_basis"]],
        ),
        (
            "hurdles",
            "不同折现率下的每份价值",
            f["hurdles"],
            {"sell": "卖出", "buy": "买入", "sensitivity": "敏感性"},
            "按原版门槛逐档展示，不在档位之间插值。",
        ),
    ):
        rows = [
            [label + "   " + rate(series[k]["rate"]), series[k]["price"], k]
            for k, label in names.items()
        ]
        view["panels"].append(
            {
                "key": key,
                "title": title,
                "series": rows,
                "unit": unit,
                "period": f["quote_as_of"],
                "reference": f["price"],
                "explanation": "虚线为市场报价。" + note,
                "decimals": 6,
            }
        )


def _figure(panel: dict, folder: Path, index: int) -> str:
    key = panel["key"]
    if not panel["series"]:
        return ""
    if key == "annual":
        png = charts.annual_roe(panel["series"])
    else:
        png = charts.draw(panel)
        (folder / (key + ".png")).write_bytes(png)
    if key == "scenario":
        with Image.open(BytesIO(png)) as thumb:
            thumb.thumbnail((600, 300))
            thumb.save(folder / "preview.png")
    label = {"peers": "同行市净率对照", "returns": "股东回报拆解"}.get(
        key, panel["title"]
    )
    unit = "PB · 倍" if key == "peers" else panel["unit"]
    data = base64.b64encode(png).decode()
    note = " ".join(filter(None, [panel["explanation"], panel.get("missing_reason")]))
    return (
        f'<figure class="{key}"><figcaption><em>图 {index:02}</em>{escape(label)}'
        f"<small>{escape(unit)}　 /　{escape(str(panel['period']))}</small></figcaption>"
        f'<img alt="{escape(label)}" src="data:image/png;base64,{data}">'
        f'<div class="source">资料来源　XBorder　 · 　{escape(note)}</div></figure>'
    )


def _index(titles: list[str]) -> str:
    links = []
    for i, title in enumerate(titles, 1):
        text = re.sub(r"^\d+\.\s*", "", title)
        links.append(f'<a href="#part-{i}">{escape(text)}</a>')
    return "<nav><h3>阅读索引</h3><div>" + "".join(links) + "</div></nav>"


def html(view: dict, folder: Path) -> str:
    snapshot = view["snapshot_id"]
    if not re.fullmatch("[a-f0-9]{32}", snapshot):
        raise ValueError("invalid snapshot")
    markdown = view["markdown"]
    lines, notes = unpack(markdown)
    panels = {p["key"]: p for p in view["panels"]}
    overview = panels.pop("overview")
    fund = view.get("fund")
    symbol = view["identity"]["symbol"]
    kind = "公司深度研究"
    if fund:
        kind = fund["product"].upper() + " 基金研究"
        if fund["reference"]:
            kind += "　 /　仅供参考"
    elif view["unvalued"]:
        kind = "资料说明　 /　无法估值"
    grade = overview["warning"]
    if fund:
        grade = "覆盖评级 " + fund["quality"]["grade"] + "　 · 　" + fund["meaning"]
        if fund["reference"]:
            grade += "　仅供参考。" + (fund["quality"].get("reference_basis") or "")
    if view.get("override"):
        grade = "用户假设　" + view["title"].rsplit(" · ", 1)[-1] + "。 " + grade
    lead = [t.lstrip("> ") for t in lines if t.startswith(">")]
    # Lead with the same published quote-currency comparison as the preview.
    # The producer's full conclusion is retained in its original section below.
    opening = [overview["explanation"]]
    if fund:
        base = fund["scenarios"]["base"]
        opening = [
            (
                f"**基准情景**　按 {rate(base['rate'])} 折现，对应价值 "
                f"{base['price']:.6f} {overview['unit']}。"
            )
        ]
        if fund.get("base_assumptions"):
            opening.append(fund["base_assumptions"])
        if lead and len(lead[0]) <= 230:
            opening.append(lead[0])
    elif not view["unvalued"]:
        opening.extend(
            t for t in lead[:2] if t.startswith(("终值", "模型")) and len(t) <= 140
        )
    lead_html = "".join(f"<p>{inline(t)}</p>" for t in opening)
    number_figure = 0

    def insert(key: str) -> str:
        nonlocal number_figure
        panel = panels.pop(key, None)
        if not panel or not panel.get("series"):
            return ""
        number_figure += 1
        return _figure({**panel, "symbol": symbol}, folder, number_figure)

    main_chart = insert("scenario")
    points = roe_series(lines)
    if points:
        panels["annual"] = {
            "key": "annual",
            "title": "历史净资产收益率",
            "unit": "ROE · %",
            "period": f"{points[0][0]} – {points[-1][0]}",
            "series": points,
            "explanation": "按原报告逐年披露值列示。",
        }

    def illustrate(text: str) -> str:
        for pattern, key in (
            ("年度基本面|年度历史与估值", "annual"),
            ("当前估值与股东回报|可比性差异", "peers"),
            ("七年增长与回报|股东回报拆解", "returns"),
            ("基准情景.*预测|期末终值", "bridge"),
            (r"(?:Hurdle|折现率)\s*估值|三情景（|三档估值", "hurdles"),
            ("当前市价隐含|模型失效条件", "sensitivity"),
        ):
            if re.search(pattern, text, re.IGNORECASE):
                return insert(key)
        return ""

    focus = ""
    if fund:
        levels = fund["hurdles"]
        focus = (
            '<div class="focus"><b>折现率与对应值</b>'
            + "　 /　".join(
                f"{rate(levels[k]['rate'])}　{levels[k]['price']:.6f}"
                for k in ("sell", "buy", "sensitivity")
            )
            + f"　{escape(overview['unit'])}</div>"
        )
    elif not view["unvalued"]:
        topics = overview.get("risk_topics", [])[:3]
        reporting = overview.get("reporting_currency")
        highlights = []
        if reporting and reporting != view["currency"]:
            highlights.append(
                f"<b>币种口径</b>财务报表使用 {escape(reporting)}，"
                f"报价和上图情景估值使用 {escape(view['currency'])}。"
            )
        if topics and sum(map(len, topics)) <= 72:
            highlights.append("<b>主要风险</b>" + "　 /　".join(map(escape, topics)))
        if highlights:
            focus = '<div class="focus">' + "<br>".join(highlights) + "</div>"
    body, titles = article(lines, illustrate)
    visuals = "".join(insert(key) for key in list(panels))
    if visuals:
        body += f"<h2>估值图解</h2>{visuals}"
    appendix = []
    if notes.notes:
        appendix.append("<h3>数据质量与口径说明</h3>")
        appendix.extend(f'<p class="bullet">{inline(t)}</p>' for t in notes.notes if t)
    if notes.ledger:
        appendix.append(
            "<p>股数与披露日期详见上述说明，逐笔依据可在原版报告中查阅。</p>"
        )
    if fund:
        q = fund["quality"]
        if view.get("comparison"):
            appendix.append("<h3>同一资料下各模型的悲观、基准、乐观估值</h3>")
            appendix.extend(f"<p>{inline(t)}</p>" for t in view["comparison"])
        for note in (q.get("reference_basis"), *q["limitations"]):
            if note:
                appendix.append(f'<p class="bullet">{inline(note)}</p>')
        if q.get("reject_if"):
            appendix.append("<h3>模型不适用的情形</h3>")
            appendix.extend(
                f'<p class="bullet">{inline(t)}</p>' for t in q["reject_if"]
            )
    if view.get("override"):
        appendix.append(f"<p>{inline(view['override'])}</p>")
    return Template(TEMPLATE_PATH.read_text("utf8")).substitute(
        kind=escape(kind),
        product="fund" if fund else "company",
        name=escape(view["identity"]["name"]),
        symbol=escape(symbol),
        snapshot=snapshot,
        stamp=escape(overview["period"]),
        grade=inline(grade),
        quote=escape(overview["price"]),
        unit=escape(overview["unit"]),
        basis=escape(overview["basis"]),
        opening=lead_html,
        chart=main_chart,
        focus=focus,
        contents=_index(titles) if titles else "",
        body=body,
        appendix='<div class="appendix"><h2>附录　数据口径与局限</h2>'
        + "".join(appendix)
        + "</div>"
        if appendix
        else "",
    )
