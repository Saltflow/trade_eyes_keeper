"""Illustrated native reports use only validated public text and published points."""

import gzip
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.valuation import FUND_VERSION
from src.valuation.reports import VALIDATOR, scope_for
from src.valuation.research_text import article, reader_line, roe_series, unpack
from tests.valuation.fund_fixture import unpack as replay


def test_native_text_preserves_research_but_never_loads_upstream_markup():
    text = """<!-- xborder-caveats:start -->
<style>body{color:red}</style><aside><ul><li>缺少分部数据</li></ul></aside>
<!-- xborder-caveats:end -->
# 研究报告
## 2. 同行比较
**不能比较** <script>alert(1)</script>
> 未核验，不能据此推断。
<img src="https://example.org/asset">
- [来源](https://example.org/data)
## 3. 预测
| 财年 | 股本 |
| --- | --- |
| FY2024 | — |"""
    lines, caveats = unpack(text)
    body, sections = article(lines, lambda _: "")
    assert sections == ["2. 同行比较", "3. 预测"]
    assert caveats.notes == ["缺少分部数据"]
    assert "未核验，不能据此推断。" in body
    assert "<strong>不能比较</strong>" in body and "<td" in body
    assert "<script" not in body and "<img" not in body and "href=" not in body
    assert "https://example.org/data" in body and "body{color" not in body


def test_visible_share_note_keeps_source_date_but_not_raw_ledger():
    _, notes = unpack("""<!-- xborder-caveats:start -->
<li>股数来源：港交所<details><summary>股数</summary>报告期 2026-11-30。原始来源：{"source":"HKEX","status":"ok","authority":"direct_disclosure","field":"HK_SHARES","nested":{"sha256":"abc"}}未核实至报价日。</details></li>
<!-- xborder-caveats:end -->""")
    assert notes.ledger
    assert notes.notes == ["股数来源：港交所报告期 2026-11-30。未核实至报价日。"]


def test_machine_receipts_stay_out_of_body_without_dropping_source_or_model():
    digest = "a" * 64
    assert unpack(f"配方 SHA-256 `{digest}`")[0] == [""]
    lines, _ = unpack(
        f"资料快照：{digest}；结果：{digest}\n模型：分红；版本：{'b' * 16}\n"
        "数据来源：2026-12-11，缺失股数"
    )
    assert lines == ["", "模型：分红", "数据来源：2026-12-11，缺失股数"]


def test_wide_table_preserves_each_value_and_repeats_row_identifier():
    def row(values):
        return "| " + " | ".join(values) + " |"

    labels = [f"列{i}" for i in range(12)]
    values = [f"值{i}" for i in range(12)]
    lines = [row(labels), row(["---"] * 12), row(values)]
    body, _ = article(lines, lambda _: "")
    assert body.count("<table") == 2
    assert body.count(">值0<") == 2
    for cell in labels[1:] + values[1:]:
        assert body.count(">" + cell + "<") == 1


def test_annual_chart_uses_only_contiguous_observations():
    table = ["| 财年 | ROE |", "|---|---|", "| FY2023 | 9.1% |", "| FY2024 | -2.2% |"]
    assert roe_series(table) == [("2023", "9.1%"), ("2024", "-2.2%")]
    assert not roe_series(table + ["| FY2026 | 4.2% |"])
    assert not roe_series(table + ["| FY2025 | — |"])


def test_illustrated_only_valid_on_prepare():
    base = {"op": "prepare", "snapshot_id": "snapshot", "illustrated": True}
    assert VALIDATOR.is_valid(base)
    assert not VALIDATOR.is_valid(dict(base, original=True))
    assert not VALIDATOR.is_valid(dict(base, op="read"))


@pytest.mark.parametrize("symbol", ["510300.SS", "508091", "C38U.SI"])
def test_illustrated_fund_archive(jobs, monkeypatch, now, symbol):
    from datetime import datetime, timezone

    from src.valuation.identity import fund_product

    now = datetime(2026, 12, 13, 15, tzinfo=timezone.utc)
    for module in ("artifacts", "reports", "jobs", "snapshots"):
        monkeypatch.setattr(f"src.valuation.{module}.utcnow", lambda: now)
    (jobs.runner.engine / "xborder/__init__.py").write_text(
        f'__version__ = "{FUND_VERSION}"'
    )

    def export(command, *_):
        receipt = replay(Path(command[3]).parent, symbol)
        return 0, json.dumps(receipt).encode()

    monkeypatch.setattr(jobs.runner, "_run", export)
    from src.valuation.research_layout import html

    def render(view, folder, *_):
        (folder / "report.html").write_text(html(view, folder), encoding="utf8")
        (folder / "report.pdf").write_bytes(b"stub")

    monkeypatch.setattr("src.valuation.renderer.render", render)
    scope = scope_for("chat", "alice")
    result = jobs.query(
        scope,
        "req",
        {"op": "get", "symbols": [symbol], "product": fund_product(symbol)},
        "query",
    )
    item = result["data"]["items"][0]
    api = jobs.reports
    api.allowed = lambda _: True
    api.transport = Mock()
    query = {"op": "prepare", "snapshot_id": item["snapshot_id"], "illustrated": True}
    reply = api.query("chat", "alice", "preview", query, "req")
    assert reply["state"] == "requires_confirmation", reply
    data = reply["data"]
    assert (
        data["reference"] == item["fund"]["reference"] and not data["trigger_supported"]
    )
    assert [a["name"] for a in data["attachments"]] == [
        "scenario.png",
        "hurdles.png",
        "report.pdf",
    ]
    _, files, _ = api.archive.read(scope, data["report_id"])
    assert "report.md" not in files
    rendered = files["report.html"].decode()
    assert "阅读索引" in rendered and symbol in rendered
    scenario = item["fund"]["scenarios"]["base"]
    assert f"对应价值 {scenario['price']:.6f}" in rendered.split("<article>")[0]
    if symbol == "C38U.SI":
        assert (
            "SGD/信托单位" in rendered
            and "/trust_unit" not in rendered.split("<article>")[0]
        )
    assert "reference=true" not in rendered or item["fund"]["reference"]
    assert "markdown" not in json.loads(files["view.json"])
    api.transport.assert_not_called()


def test_cross_currency_cover_uses_published_values_and_risk_topics(tmp_path):
    from src.valuation.report_view import build_view
    from src.valuation.research_layout import html

    path = Path(__file__).parent / "oil/v1.json.gz"
    envelope, bundle, markdown, _ = json.loads(gzip.decompress(path.read_bytes()))
    stock = envelope["stock"]
    snapshot = {
        "snapshot_id": "a" * 32,
        "model_fingerprint": "fixture",
        "envelope_sha256": "fixture",
        "published_at": "2026-12-13T00:00:00+08:00",
        "identity": {
            "name": envelope["name"],
            "symbol": envelope["symbol"],
            "market": "HK",
        },
        "grid": envelope["hurdles"]["grid"],
        "scenarios": stock["scenarios"],
        "gaps": [],
    }
    view = build_view("test", snapshot, envelope, bundle, markdown)
    body = html(view, tmp_path)
    cover = body.split("<article>")[0]
    price = stock["scenarios"]["base"]["hurdle_prices_quote"]["0.07"]
    assert f"基准情景对应 {price:.2f} HKD / 股" in cover
    assert "按 7% 的要求年回报率折现" in cover
    assert "财务报表使用 CNY" in cover and "使用 HKD" in cover
    assert "油价与实现价格" in cover and "资本开支与储量接续" in cover
    assert "xborder-caveats" not in body and "阅读索引" not in cover
    view["markdown"] = "## Hurdle 估值\n## 风险"
    article_html = html(view, tmp_path).split("<article>")[1]
    assert article_html.index('class="hurdles"') < article_html.index("风险")


def test_rates_and_pagination_keep_all_rows_and_source_urls():
    assert reader_line("## Hurdle 估值") == "## 折现率 估值"
    assert reader_line("7% hurdle 买入价") == "7% 折现率 买入价"
    assert reader_line("https://example.org/hurdle") == "https://example.org/hurdle"
    assert reader_line("hurdle_prices_quote") == "hurdle_prices_quote"
    rows = ["| 年度 | 金额 |", "| --- | --- |"]
    rows.extend(f"| {year} | — |" for year in range(2015, 2026))
    body, _ = article(rows, lambda _: "")
    assert body.count("break-after:avoid") == body.count("break-before:avoid") == 1
    assert body.count("<tr") == 12


def test_direct_share_source_without_status_preserves_material_evidence():
    raw = """<!-- xborder-caveats:start -->
<li>采用披露股数 1.35bn，报告期 2026-09-30。原始来源：{"source":"issuer",
"field":"TOTAL_SHARE","authority":"direct_disclosure","value":1350000000,
"notice_date":"2026-10-29","origin":{"sha256":"redact-me","stale":true}}未核实至报价日。</li>
<!-- xborder-caveats:end -->"""
    _, notes = unpack(raw)
    assert notes.ledger
    note = notes.notes[0]
    assert "1.35bn" in note and "2026-09-30" in note and "2026-10-29" in note
    assert "缺口" in note and "未核实至报价日" in note
    assert "redact-me" not in note and "direct_disclosure" not in note
    assert "收入增长率=0.1" in reader_line("|revenue_growth=0.1|")
    assert "缺少" in reader_line("[peers_insufficient] 缺少可比公司")
