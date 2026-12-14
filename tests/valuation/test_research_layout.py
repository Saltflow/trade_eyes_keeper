"""Illustrated native reports use only validated public text and published points."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.valuation import FUND_VERSION
from src.valuation.reports import VALIDATOR, scope_for
from src.valuation.research_text import article, roe_series, unpack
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
    base = dict(op="prepare", snapshot_id="snapshot", illustrated=True)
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
        dict(op="get", symbols=[symbol], product=fund_product(symbol)),
        "query",
    )
    item = result["data"]["items"][0]
    api = jobs.reports
    api.allowed = lambda _: True
    api.transport = Mock()
    query = dict(op="prepare", snapshot_id=item["snapshot_id"], illustrated=True)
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
    assert "reference=true" not in rendered or item["fund"]["reference"]
    assert "markdown" not in json.loads(files["view.json"])
    api.transport.assert_not_called()
