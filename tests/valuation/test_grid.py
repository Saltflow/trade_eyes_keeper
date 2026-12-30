"""Replay an existing capture through a producer with an unknown model and layout."""

import json
from datetime import datetime, timezone

import pytest

from src.valuation import Rejected, funds
from src.valuation.artifacts import sha
from src.valuation.contracts import read_package, read_receipt
from tests.valuation.fund_fixture import unpack


def test_new_model_uses_only_the_contract(tmp_path):
    now = datetime(2026, 12, 13, 15, tzinfo=timezone.utc)
    path = tmp_path / "out"
    receipt = unpack(path, "510300.SS")
    env = json.loads((path / "envelope.json").read_bytes())
    raw = json.loads((path / "bundle.json").read_bytes())
    grid = {}
    for case, row in raw["valuations"].items():
        grid[case] = {
            role: {"rate": raw["hurdles"][role], "price": row[role + "_price_quote"]}
            for role in funds.ROLES
        }
        row["assumptions"] = {"factor": 1}
    model = {
        "name": "新公式",
        "version": "future",
        "result_id": "calculated",
        "snapshot_id": "same",
        "parameters": [{"label": "假设", "unit": "倍", "key": "factor"}],
        "assumptions": {k: v["assumptions"] for k, v in raw["valuations"].items()},
        "grid": grid,
        "formulas": ["原文"],
        "origins": {},
    }
    research = {
        "active": "unknown",
        "capability": "scenario_grid",
        "models": {"unknown": model},
    }
    raw.update(
        instrument_type="etf",
        model_id="unknown",
        research=research,
        engine_version="future",
    )
    env.update(
        schema=funds.GRID,
        reference=False,
        research=research,
        generated_at=raw["generated_at"],
        as_of=raw["quality"]["evidence"]["as_of"],
        valuation_basis=raw["valuation_basis"],
        quality={
            "grade": "B",
            "selected_route": raw["valuation_basis"],
            "sources": env["sources"],
            "limitations": ["范围"],
        },
        producer_version="future",
        meaning="公式说明",
        unit="CNY/份",
    )
    receipt.update(schema=funds.GRID, reference=False, producer_version="future")

    def publish():
        for key, body in [
            ("raw", json.dumps(raw).encode()),
            ("markdown", "## 新版\n正文".encode()),
        ]:
            record = env["artifacts"][key]
            (path / record["path"]).write_bytes(body)
            record["sha256"] = sha(body)
        env["artifacts"]["markdown"]["sections"] = ["新版"]
        data = json.dumps(env).encode()
        (path / "envelope.json").write_bytes(data)
        receipt["envelope_sha256"] = sha(data)
        return read_receipt(0, json.dumps(receipt).encode(), receipt["symbol"])

    inputs = {}
    sealed = publish()
    read_package(path, sealed, now, report_inputs=inputs)
    fund = inputs["fund"]
    assert fund["model_name"] == "新公式" and "假设 1倍" in fund["base_assumptions"]
    assert fund["scenarios"]["high"] == grid["high"]["buy"]
    from src.valuation.completion import foreground

    item = {
        "fund": fund,
        "snapshot_id": "example",
        "identity": {"symbol": receipt["symbol"]},
        "quote_as_of": fund["quote_as_of"],
    }
    for roles in (["sell"], ["sell", "sensitivity"]):
        rates = [grid["base"][role]["rate"] for role in roles]
        chosen = funds.select(item, {"scenarios": ["base"], "hurdles": rates})
        text = foreground({"data": {"items": [chosen]}}, "")
        assert "新公式" in text and "7.00%" not in text
        for role in roles:
            assert f"{grid['base'][role]['price']:.4f}" in text
    receipt.pop("envelope_sha256")
    with pytest.raises(Rejected):
        read_receipt(0, json.dumps(receipt).encode(), receipt["symbol"])
    grid["high"]["buy"]["price"] += 1
    updated = publish()
    with pytest.raises(Rejected, match="hash_mismatch"):
        read_package(path, sealed, now)
    with pytest.raises(Rejected):
        read_package(path, updated, now)
