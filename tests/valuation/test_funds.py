"""Replay unmodified 2026-12-13 XBorder 1.7.2 receipts and UTF-8 package bytes."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.interactive.assistant.valuation_tools import invoke
from src.triggers.store import TriggerStore
from src.valuation import Rejected, funds
from src.valuation.artifacts import sha
from src.valuation.contracts import read_package, read_receipt, validate_request
from src.valuation.identity import fund_product, resolve
from src.valuation.reports import scope_for
from src.valuation.triggers import ValuationTriggers
from tests.valuation.fund_fixture import capture, unpack

SCOPE = scope_for("chat", "alice")
INDEX = ("510300.SS", "515180.SS", "510500.SS", "512810.SS")


def test_shared_fund_listing_and_closed_session():
    from datetime import date

    from src.ah_quotes import daily_close, fund_listing

    assert fund_product("180603.SZ") == "reit"
    assert resolve("180603.SZ", "reit")["symbol"] == "180603"
    assert fund_listing("180603") == ("180603", "SZSE")
    assert fund_listing("588510") == ("588510.SS", "SSE")
    with pytest.raises(Rejected, match="identity_mismatch"):
        resolve("180603.SS", "reit")
    rows = [(20261229, 2.0), (20261230, 1.9)]
    assert daily_close(rows, date(2026, 12, 29)) == 2
    for bad in (rows[1:], rows + rows, [(20261229, float("nan"))]):
        with pytest.raises(ValueError):
            daily_close(bad, date(2026, 12, 29))


def test_conditional_not_a_trigger_or_a_market_call():
    from src.valuation.completion import _summary
    from src.valuation.triggers import _expand

    item = {
        "state": "ready",
        "identity": {"symbol": "180603"},
        "quote_as_of": None,
        "research_kind": "conditional",
        "conditions": ["现金流有待核实"],
        "snapshot_id": "fixture",
        "fund": {
            "hurdle_basis": "discount_only",
            "meaning": "仅供研究",
            "unit": "CNY/份",
            "scenarios": {"base": {"price": 2, "rate": 0.07}},
            "quality": {"limitations": ["缺报价"]},
        },
    }
    text = _summary(item)
    assert "条件估值" in text and "仅改变折现率" in text and "2.0000" in text
    assert "报价日" not in text and "基准" not in text
    with pytest.raises(Rejected, match="threshold_unusable"):
        _expand(item, {})


@pytest.fixture
def now():
    return datetime(2026, 12, 13, 15, tzinfo=timezone.utc)


@pytest.mark.parametrize("symbol", [*sorted(funds.V3_SYMBOLS), *INDEX])
def test_producer_contract(tmp_path, symbol, now):
    path = tmp_path / "out"
    receipt = unpack(path, symbol)
    inputs = {}
    env, checksum, gaps = read_package(path, receipt, now, report_inputs=inputs)
    assert not gaps and checksum == sha((path / "envelope.json").read_bytes())
    assert env == json.loads((path / "envelope.json").read_bytes())
    fund = inputs["fund"]
    assert fund["product"] == fund_product(symbol)
    assert fund["quality"]["sources"] and fund["quality"]["limitations"]
    assert set(fund["hurdles"]) == set(funds.ROLES)
    assert set(fund["scenarios"]) == set(funds.KEYS)
    assert "hurdle_prices_quote" not in json.dumps(fund)
    if symbol in INDEX:
        assert env["schema"] == "xborder.export/1"
        for name, row in env["etf"]["scenarios"].items():
            for role in funds.ROLES:
                assert fund["inputs"]["grid"][name][role] == {
                    "price": row[role + "_price_quote"],
                    "rate": env["hurdles"][role],
                }
    else:
        assert env["schema"] == funds.SCHEMA and fund == env
        assert receipt["reference"] is fund["reference"]
    if symbol == "C38U.SI":
        assert fund["hurdles"]["sell"] != fund["scenarios"]["high"]
    with pytest.raises(Rejected, match="stale_source"):
        read_package(path, receipt, now + timedelta(days=2))


@pytest.mark.parametrize(
    "symbol",
    ["508091", "159655.SZ", "520550.SS", "510300.SS", "515180.SS", "C38U.SI", "G3B.SI"],
)
def test_query_report_and_trigger_boundary(jobs, monkeypatch, now, tmp_path, symbol):
    for module in ("artifacts", "reports"):
        monkeypatch.setattr(f"src.valuation.{module}.utcnow", lambda: now)
    exports = []

    def export(command, *_):
        assert command[:2] == ["export", symbol]
        exports.append(symbol)
        receipt = unpack(Path(command[3]).parent, symbol)
        return 0, json.dumps(receipt).encode()

    monkeypatch.setattr(jobs.runner, "_run", export)
    product = fund_product(symbol)
    code = symbol.removesuffix(".SS").removesuffix(".SZ")
    bot = Mock(valuation=jobs)
    context = {
        "id": "turn",
        "sender": "alice",
        "chat": "chat",
        "message_id": "m",
        "original_text": f"查询 {code} {product.upper()} 估值和报告",
    }
    bot._turn_context.current = context
    bot._active_turns = {"turn": context}
    args = {"op": "get", "symbols": [symbol], "product": product}
    response = invoke(bot, "chat", "alice", args)
    assert response["state"] == "ready", response
    item = response["data"]["items"][0]
    sid = item["snapshot_id"]
    f = item["fund"]
    assert item["trigger_supported"] is False and "scenarios" not in item
    assert item["identity"]["symbol"] == symbol
    assert jobs.snapshots.by_id("other", sid, jobs.runner.fingerprint(), now) is None
    cached = jobs.query(
        SCOPE, "r", dict(args, scenarios=["base"], hurdles=[0.07]), "again"
    )
    selected = cached["data"]["items"][0]
    assert selected["cache_hit"] and selected["snapshot_id"] == sid
    assert selected["fund"]["scenarios"] == {"base": f["scenarios"]["base"]}
    assert selected["fund"]["hurdles"] == {"buy": f["hurdles"]["buy"]}
    bad = jobs.query(SCOPE, "r", dict(args, hurdles=[0.08]), "unknown")
    assert bad["state"] == "unsupported" and "fund" not in bad["data"]["items"][0]
    api = jobs.reports
    api.allowed = lambda chat: True
    api.transport = Mock(return_value={"status": "delivered"})
    report = api.query(
        "chat",
        "alice",
        "draft",
        {"op": "prepare", "snapshot_id": sid, "include_html": True},
        "r",
    )
    assert report["state"] == "requires_confirmation", report
    data = report["data"]
    assert (
        data["snapshot_id"] == sid
        and not data["include_html"]
        and not data["thumbnail"]
    )
    assert data["reference"] is f["reference"] and not data["trigger_supported"]
    assert [a["name"] for a in data["attachments"]] == ["report.md"]
    assert data["attachments"][0]["sha256"] == f["artifacts"]["markdown"]["sha256"]
    assert all(
        t in data["preview"]
        for t in [funds.UNSUPPORTED, f["unit"], *f["quality"]["limitations"]]
    )
    for point in [*f["scenarios"].values(), *f["hurdles"].values()]:
        assert (
            f"{point['price']:.6f}" in data["preview"]
            and f"{point['rate']:.2%}" in data["preview"]
        )
    _, files, _ = api.archive.read(SCOPE, data["report_id"])
    assert set(files) == {"report.md", "view.json"}
    assert json.loads(files["view.json"])["fund"] == f
    assert files["report.md"] == capture(symbol)["files"]["report.md"].encode()
    assert not api.transport.called
    token = data["confirmation_token"]
    assert api.activate("chat", "alice", "draft", token)
    assert (
        api.confirm("chat", "alice", "send", sha(token.encode()), "r")["state"]
        == "delivered"
    )
    assert api.transport.call_args.args[1:3] == ("report.md", files["report.md"])
    history = api.query("chat", "alice", "find", {"op": "find", "symbol": code}, "r")
    assert history["data"]["reports"][0]["report_id"] == data["report_id"]
    trigger = ValuationTriggers(
        TriggerStore(tmp_path / "t.db"), jobs, dict, clock=lambda: now
    )
    for kind, field in (
        ("stock_price", "rate"),
        ("stock_price", "hurdle"),
        ("fund_price", "rate"),
    ):
        line = {"snapshot_id": sid, "scenarios": ["base"], field: 0.07}
        reply = trigger.preview(
            "alice",
            "chat",
            "p",
            {"action": "create", "kind": kind, "lines": [line]},
            original_text="悲观和基准 7%",
        )
        assert reply["state"] == "unsupported" and not reply["data"]
        assert reply["error"]["code"] == "fund_trigger_unsupported"
    (jobs.runner.root / sid / "report.md").write_bytes(b"changed")
    bad = api.query(
        "chat", "alice", "tamper", {"op": "prepare", "snapshot_id": sid}, "r"
    )
    assert bad["error"]["code"] == "snapshot_invalid"
    assert exports == [symbol]


def test_nav_refusal_and_types(jobs):
    receipt = capture("518660.SS")["receipt"]
    with pytest.raises(Rejected, match="not_valued"):
        read_receipt(0, json.dumps(receipt).encode(), "518660.SS")
    reply = jobs.query(
        SCOPE, "r", {"op": "get", "product": "etf", "symbols": ["518660"]}, "gold"
    )
    assert reply["state"] == "unsupported" and reply["error"]["code"] == "not_valued"
    assert "snapshot_id" not in reply["data"]["items"][0]
    assert not jobs._runs(SCOPE, reply["job_id"])[1]
    assert resolve("508091.SH", "reit")["symbol"] == "508091"
    assert resolve("159655", "etf")["symbol"] == "159655.SZ"
    for code, product in [("601318", "reit"), ("508091", "etf"), ("510300", "reit")]:
        with pytest.raises(Rejected, match="product_unsupported"):
            validate_request({"op": "get", "product": product, "symbols": [code]})
    with pytest.raises(Rejected, match="product_unsupported"):
        resolve("508091")
    with pytest.raises(Rejected, match="identity_mismatch"):
        resolve("510300.SZ", "etf")


@pytest.mark.parametrize(
    "change",
    [
        "price",
        "rate",
        "hurdles",
        "reference",
        "grade",
        "sources",
        "unit",
        "basis",
        "version",
        "schema",
        "model",
        "profile",
        "as_of",
        "stock",
        "artifact",
        "missing",
        "raw",
    ],
)
def test_no_mixed_or_forged_v3(tmp_path, now, change):
    p = tmp_path / "out"
    receipt = unpack(p, "508091")
    path = p / "envelope.json"
    env = json.loads(path.read_bytes())
    if change in ("price", "rate"):
        env["scenarios"]["base"][change] *= 1.01
    elif change == "hurdles":
        env["hurdles"]["sell"]["price"] *= 1.01
    elif change == "reference":
        receipt["reference"] = False
    elif change == "grade":
        env["quality"]["grade"] = "A"
    elif change == "sources":
        env["quality"]["sources"][0]["sha256"] = "0" * 64
    elif change == "artifact":
        env["artifacts"]["markdown"]["path"] = "../report.md"
    elif change == "missing":
        del env["scenarios"]["low"]
    elif change == "raw":
        (p / "bundle.json").write_bytes(b"{}")
    else:
        key = {"basis": "valuation_basis", "version": "producer_version"}.get(
            change, change
        )
        env[key] = "stock"
    path.write_bytes(json.dumps(env).encode())
    with pytest.raises(Rejected):
        read_package(p, receipt, now)


@pytest.mark.parametrize("symbol", ["515180.SS", "159655.SZ"])
@pytest.mark.parametrize("change", ["short", "days", "unvalued", "failure"])
def test_no_backfill(tmp_path, now, symbol, change):
    p = tmp_path / "out"
    receipt = unpack(p, symbol)
    raw = json.loads((p / "bundle.json").read_bytes())
    env = json.loads((p / "envelope.json").read_bytes())
    if change == "short":
        raw["etf_metrics"]["annual"].pop()
    elif change == "days":
        raw["etf_metrics"]["annual"][0]["sample_days"] = funds.MIN_TRADING_DAYS - 1
        raw["quality"]["evidence"]["sample_days"][0] = funds.MIN_TRADING_DAYS - 1
    elif change == "unvalued":
        raw["valuations"] = {}
    else:
        raw["model_failure"] = ["暂停估价"]
    data = json.dumps(raw).encode()
    (p / "bundle.json").write_bytes(data)
    env["artifacts"]["raw"]["sha256"] = sha(data)
    (p / "envelope.json").write_bytes(json.dumps(env).encode())
    with pytest.raises(Rejected, match="not_valued"):
        read_package(p, receipt, now)


def test_unvalued_receipt_without_package_or_backfill():
    receipt = capture("510300.SS")["receipt"]
    receipt.update(status="unvalued", warnings=["指数只有 3 个完整年度历史，少于 7 年"])
    with pytest.raises(Rejected, match="not_valued") as caught:
        read_receipt(0, json.dumps(receipt).encode(), "510300.SS")
    assert "历史不足" in caught.value.error["message"]


@pytest.mark.parametrize("symbol", ["510300.SS", "159655.SZ", "C38U.SI"])
def test_fund_admission_depends_on_product_and_schema(
    tmp_path, now, symbol, relabel_producer
):
    folder = tmp_path / "fund"
    receipt = unpack(folder, symbol)
    relabel_producer(folder, receipt, "2.0.0")
    env, _, gaps = read_package(folder, receipt, now)
    assert not gaps and env["producer_version"] == "2.0.0"


def test_wrong_contract_cannot_bypass_fund_gate():
    receipt = capture("159655.SZ")["receipt"]
    for change in (
        {"product": "stock"},
        {"producer_version": ""},
        {"reference": 0},
        {"schema": "xborder.reference/1"},
    ):
        with pytest.raises(Rejected):
            read_receipt(0, json.dumps({**receipt, **change}).encode(), "159655.SZ")
    for k in ("reference", "schema"):
        del receipt[k]
    with pytest.raises(Rejected, match="product_unsupported"):
        read_receipt(0, json.dumps(receipt).encode(), "159655.SZ")
