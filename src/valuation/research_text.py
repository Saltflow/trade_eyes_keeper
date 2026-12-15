"""Typeset XBorder's restricted Markdown dialect. Never interpret source HTML."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from html import escape
from html.parser import HTMLParser


class Caveats(HTMLParser):
    """Read the human notes. The nested share ledger is a machine JSON export."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.notes: list[str] = []
        self.depth = 0
        self.ledger = False
        self.in_item = False
        self.summary = False
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self.hidden += 1
        elif tag == "details":
            self.depth += 1
        elif tag == "summary":
            self.summary = True
        elif tag == "li":
            self.notes.append("")
            self.in_item = True

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.hidden = max(self.hidden - 1, 0)
        elif tag == "details":
            self.depth -= 1
        elif tag == "summary":
            self.summary = False
        elif tag == "li":
            self.in_item = False

    def handle_data(self, data):
        if self.in_item and not self.hidden and not self.summary:
            # The first three warnings are already expanded, so an A02
            # receipt can occur at depth 1. Preserve prose on either side.
            if self.depth and "{" in data:
                text, _, tail = data.partition("{")
                try:
                    record, end = json.JSONDecoder().raw_decode("{" + tail)
                except ValueError:
                    record = None
                if (
                    isinstance(record, dict)
                    and "status" in record
                    and (
                        "policy" in record
                        or {"source", "field", "authority"} <= record.keys()
                    )
                ):
                    self.ledger = True
                    text = text.removesuffix("原始来源：")
                    if text.strip() not in self.notes[-1]:
                        self.notes[-1] += text
                    self.notes[-1] += ("{" + tail)[end:]
                    return
            self.notes[-1] += data


def unpack(markdown: str) -> tuple[list[str], Caveats]:
    notes = Caveats()
    text = markdown.lstrip("\ufeff").strip()
    start, end = "<!-- xborder-caveats:start -->", "<!-- xborder-caveats:end -->"
    if text.startswith(start) and end in text:
        block, _, text = text.partition(end)
        notes.feed(block)
        notes.close()
        notes.notes = [_reader_note(note, notes) for note in notes.notes]
    return [reader_line(line.strip()) for line in text.splitlines()], notes


def _reader_note(text: str, notes: Caveats) -> str:
    """A direct share receipt can lack status and span multiple HTML nodes."""
    head, marker, tail = text.partition("原始来源：")
    if marker and tail.lstrip().startswith("{"):
        tail = tail.lstrip()
        try:
            record, end = json.JSONDecoder().raw_decode(tail)
        except ValueError:
            record = None
        if (
            isinstance(record, dict)
            and {"source", "field", "authority", "value"} <= record.keys()
            and record["authority"] == "direct_disclosure"
        ):
            notes.ledger = True
            date = record.get("notice_date")
            notice = (
                f"公告日 {date}。"
                if isinstance(date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date)
                else ""
            )
            flags = record.get("origin")
            if isinstance(flags, dict) and (
                flags.get("stale") or flags.get("refresh_failed")
            ):
                notice += "来源存在时效或刷新缺口。"
            text = head + notice + tail[end:]
    return reader_line(text)


FIELD_NAMES = {
    "revenue_growth": "收入增长率",
    "net_margin": "净利率",
    "reinvestment_roe": "再投资净资产收益率",
    "issue_price_fin": "发行价（财报币种）",
    "available_cash_fin": "可用现金（财报币种）",
    "transition_years": "过渡年数",
    "price_factor": "油价系数",
    "gas_price_factor": "气价系数",
    "cost_factor": "成本系数",
    "volume_growth": "产量增长率",
    "incremental_tax_rate": "增量税率",
    "fcf_conversion": "自由现金流转化率",
    "reserve_replacement": "储量替代率",
    "finding_cost_cny_boe": "勘探成本（元/桶油当量）",
    "steady_retention": "稳态留存率",
    "steady_cash_per_share": "稳态每股现金",
    "perpetual_growth": "永续增长率",
    "payout": "派息率",
    "roe": "净资产收益率",
    "gas": "气价",
    "price": "价格",
    "volume": "数量",
    "cost": "成本",
}
SOURCE_NAMES = {
    "reserves": "储量",
    "production_target": "产量目标",
    "quarterly": "季度报告",
    "unit_cost": "单位成本",
    "cost_components": "成本拆分",
    "levy": "特别收益金",
    "dividend": "股息",
    "shares": "股本",
    "fx": "汇率",
}


def reader_line(line: str) -> str:
    """Omit machine bookkeeping only. Keep dates, caveats and negative findings."""
    if line in {"<!-- xborder-caveats:start -->", "<!-- xborder-caveats:end -->"}:
        return ""
    if re.fullmatch(r"资料快照：[0-9a-f]{64}；结果：[0-9a-f]{64}", line):
        return ""
    if line == "- 数据缓存、URL、检索时间与 SHA-256 保存在 `data/cache/*.meta.json`。":
        return ""
    if re.fullmatch(r"(?:- )?配方 SHA-256[ ：:]+`?[a-f0-9]{64}`?", line):
        return ""
    if line.startswith("模型："):
        line = re.sub(r"；版本：[0-9a-f]{16,64}$", "", line)
    if line.startswith("**覆盖评级"):
        line = re.sub(r"（qualified，路径 [a-z_]+，无例外）", "", line)
    if line.startswith("|"):
        line = re.sub(
            r"(^\|\s*|[；|]\s*)([a-z_]+)(?=[=:]|\s*\|)",
            lambda m: m[1] + FIELD_NAMES.get(m[2], m[2]),
            line,
        )
        line = line.replace(
            "eastmoney:TOTAL_SHARE reconciled to period-end parent equity / BPS",
            "东方财富总股本，与期末归母权益和每股净资产交叉核对",
        )
        line = line.replace(
            "Eastmoney RPT_F10_FINANCE_MAINFINADATA TOTAL_SHARE",
            "东方财富主要财务指标 · 总股本",
        )
    line = line.replace("[industry_link_missing] ", "").replace(
        "[peers_insufficient] ", ""
    )
    line = line.replace(
        "公司页未披露有效 industry 链接", "公司资料未提供可用的行业分类链接"
    )
    line = line.replace("完整地址见 source_detail", "完整地址见原版报告")
    line = line.replace("原始记录见 source_detail", "原始记录见原版报告")
    line = line.replace("详见 source_detail", "详见原版报告")
    line = line.replace(
        "保留原已出价路径，未改专用模型为正常结果。",
        "估值仍采用财务代理，行业专用模型的限制仍然适用。",
    )
    line = line.replace(
        "price_provider: tencent_ah_close", "报价来源为腾讯证券 A/H 股收盘价"
    )
    line = line.replace("valuation_fx.yaml 固定换算", "模型预设的固定汇率换算")
    if "://" not in line:
        line = line.replace("quarterly_yoy", "同报告期累计同比")
        line = line.replace("paired_ttm", "同口径滚动十二个月")
        line = line.replace("paired_annual", "同口径全年")
        line = line.replace("oil_gas", "油气").replace("/trust_unit", "/信托单位")
        line = re.sub(
            r"(?<![A-Za-z_])hurdle(?![A-Za-z_])", "折现率", line, flags=re.IGNORECASE
        )
    return line


def inline(text: str) -> str:
    # This order is intentional. No link target, stylesheet, image or HTML
    # element from an upstream document can become an active resource.
    text = escape(text)
    text = re.sub(r"\*\*([^*\n]+)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"\[([^\]\n]{1,160})\]\((https?://[^)\s]+)\)", r"\1 · \2", text)
    return re.sub(r"\x60([^\x60\n]+)\x60", r"<code>\1</code>", text)


def _cells(line: str) -> list[str]:
    cells = re.split(r"(?<!\\)\|", line.strip().removeprefix("|").removesuffix("|"))
    return [t.strip().replace(r"\|", "|") for t in cells]


def roe_series(lines: list[str]) -> list[tuple[str, str]]:
    """Read displayed annual observations. Do not bridge missing years."""
    for i, line in enumerate(lines):
        if not line.startswith("|"):
            continue
        fields = _cells(line)
        if fields[0] not in ("年度", "财年") or "ROE" not in fields:
            continue
        col = fields.index("ROE")
        points = []
        for row in lines[i + 2 :]:
            if not row.startswith("|"):
                break
            fields = _cells(row)
            year = fields[0].removeprefix("FY")
            if (
                len(fields) <= col
                or not re.fullmatch("[0-9]{4}", year)
                or not re.fullmatch(r"-?\d{1,4}(?:\.\d{1,3})?%", fields[col])
            ):
                return []
            if points and int(year) != int(points[-1][0]) + 1:
                return []
            points.append((year, fields[col]))
        # Only draw if the whole series fits with distinct labels on A4.
        return points if 2 <= len(points) <= 10 else []
    return []


def _table(lines: list[str]) -> str:
    rows = [_cells(line) for line in lines]
    if len(rows) < 2 or not all(re.fullmatch(r":?-+:?", x) for x in rows[1]):
        return "".join(f"<p>{inline(t)}</p>" for t in lines)
    del rows[1]
    n = max(map(len, rows))
    for row in rows:
        row.extend([""] * (n - len(row)))
    # Wide tables continue horizontally with their original identifier column.
    groups = [list(range(n))]
    if n > 10:
        groups = [[0, *range(i, min(i + 6, n))] for i in range(1, n, 6)]
    pieces = []
    for part, group in enumerate(groups, 1):
        count = len(group)
        labels = [rows[0][i] for i in group]
        numeric = [
            all(
                re.fullmatch(r"[-–—+ ¥$€%.0-9,/()xX倍年月日:]+|N/M", r[i])
                for r in rows[1:]
            )
            for i in group
        ]
        sizes = [max(len(r[i]) for r in rows) for i in group]
        # Give long narrative columns extra space without squeezing the data.
        weights = [max(8, min(size, 36 if count < 5 else 18)) for size in sizes]
        if count == 2:
            weights = [32, 68] if sizes[1] > 36 else [52, 48]
        cols = "".join(
            f'<col style="width:{100 * w / sum(weights):.3f}%">' for w in weights
        )
        caption = (
            f"<caption>分栏　{part} / {len(groups)}</caption>"
            if len(groups) > 1
            else ""
        )
        head = "".join(f"<th>{inline(label)}</th>" for label in labels)
        body = []
        for row in rows[1:]:
            cells = []
            for i, num in zip(group, numeric):
                css = ' class="num"' if num and i else ""
                cells.append(f"<td{css}>{inline(row[i])}</td>")
            emphasis = ' class="base"' if row[0] in ("基准", "基准情景", "base") else ""
            body.append(f"<tr{emphasis}>{''.join(cells)}</tr>")
        style = "dense" if count >= 7 else "standard"
        if sum(len(r[i]) for r in rows for i in group) < 430 and len(rows) <= 9:
            style += " compact"
        # Short rows should travel in pairs across a page break. A single
        # enormous tbody would prevent pagination of long historical series.
        if len(body) >= 4 and "compact" not in style:
            body[0] = body[0].replace("<tr", '<tr style="break-after:avoid"', 1)
            body[-1] = body[-1].replace("<tr", '<tr style="break-before:avoid"', 1)
        pieces.append(
            f'<table class="{style}">{caption}<colgroup>{cols}</colgroup><thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody></table>'
        )
    return "".join(pieces)


def article(
    lines: list[str], illustrate: Callable[[str], str]
) -> tuple[str, list[str]]:
    sections, blocks = [], []
    i = 0
    while i < len(lines):
        text = lines[i]
        i += 1
        if not text or text in ("---", "***"):
            continue
        if text.startswith("|"):
            start = i - 1
            while i < len(lines) and lines[i].startswith("|"):
                i += 1
            blocks.append(_table(lines[start:i]))
        elif match := re.fullmatch(r"(#{1,6})\s+(.+)", text):
            level = min(4, len(match[1]))
            title = match[2]
            label = inline(title)
            if level == 1:
                blocks.append(f'<div class="original">{label}</div>')
                continue
            anchor = ""
            if level == 2:
                sections.append(title)
                anchor = f' id="part-{len(sections)}"'
                label = re.sub(
                    r"^(\d+)\.\s*", lambda m: f"<b>{m[1].zfill(2)}</b>", label
                )
            blocks.append(f"<h{level}{anchor}>{label}</h{level}>")
            blocks.append(illustrate(title))
        elif "依据 {'" in text and text.endswith("'}。"):
            intro, _, source = text.partition("依据 {")
            pairs = re.findall(r"'([a-z_]+)': '([^']+)'", source)
            # Only unpack a completely recognized source list. Never execute it.
            if pairs and ", ".join(f"'{k}': '{v}'" for k, v in pairs) + "}。" == source:
                blocks.append(f"<p>{inline(intro.rstrip('。'))}。</p><h4>资料出处</h4>")
                for k, v in pairs:
                    blocks.append(
                        f'<p class="source"><b>{escape(SOURCE_NAMES.get(k, k))}</b>　{inline(v)}</p>'
                    )
            else:
                blocks.append(f"<p>{inline(text)}</p>")
        elif text.startswith(">"):
            blocks.append(f"<blockquote>{inline(text[1:].strip())}</blockquote>")
        elif text.startswith(("- ", "* ")):
            blocks.append(f'<p class="bullet">{inline(text[2:])}</p>')
        else:
            blocks.append(f"<p>{inline(text)}</p>")
    return "".join(blocks), sections
