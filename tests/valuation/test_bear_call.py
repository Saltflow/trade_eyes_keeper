import json
from datetime import date
from pathlib import Path

import pytest

from src.valuation import Rejected
from src.valuation.bear_call import query, validate
from src.valuation.runner import ExportRunner


def receipt():
    return {
        "symbol": "588000",
        "operation": "value",
        "status": "no_solution",
        "summary": "无挂牌",
        "end": "2026-12-25",
        "candidate": None,
        "gaps": [],
        "priced": [],
        "policy": {"fee": 2, "strategy": "bear_call"},
    }


def test_manual_read_only(tmp_path, monkeypatch):
    runner = ExportRunner(tmp_path, tmp_path, tmp_path)
    monkeypatch.setattr(runner, "_verify_installation", lambda: None)

    def invoke(argv, deadline, cancelled):
        assert argv[:3] == ["options", "value", "588000"]
        assert json.loads(Path(argv[4]).read_text()) == {"params": {"fee": 2}}
        Path(argv[6]).write_text(json.dumps({"options": receipt()}))
        Path(argv[8]).write_text("# 588000 2026-12-25", encoding="utf8")
        return 0, b""

    monkeypatch.setattr(runner, "_run", invoke)
    assert query(runner, "588000", {"fee": 2})[0] == receipt()
    assert not list(tmp_path.iterdir())
    with pytest.raises(Rejected):
        query(runner, "588510", {})


@pytest.mark.parametrize(
    "override",
    [
        {"symbol": "510300"},
        {"status": "ok"},
        {"operation": "screen"},
        {"policy": {"fee": 3}},
        {"candidate": {}},
        {"gaps": ["missing"]},
    ],
)
def test_no_silent_substitution(override):
    with pytest.raises(Rejected):
        validate({"options": receipt() | override}, "588000", 0, {"fee": 2})


def test_pick_matches_receipt():
    pick = {
        "entry": "2026-12-28",
        "exit": "2027-01-25",
        "expiry": "2027-01-27",
        "funded": True,
        "edge": 8,
        "strategy": "bear_call",
        "annual_return": 0.06,
        "sell": "leg1",
        "buy": "leg2",
    }
    item = dict(
        receipt(), status="ok", next=pick["entry"], candidate=pick, priced=[pick]
    )
    assert validate({"options": item}, "588000", 0, {}) == item
    pick["funded"] = False
    with pytest.raises(Rejected):
        validate({"options": item}, "588000", 0, {})


@pytest.mark.parametrize(
    "strategy", ["covered_call", "protective_put", "collar", "bear_call", "bull_call"]
)
def test_contract_legs_and_freshness(strategy):
    order = {
        "strategy": strategy,
        "entry": "2026-12-28",
        "exit": "2027-01-27",
        "expiry": "2027-01-27",
        "funded": True,
        "edge": 0,
        "annual_return": 0.05,
        "sell": None if strategy == "protective_put" else "12345678",
        "buy": None if strategy == "covered_call" else "87654321",
    }
    params = {"strategy": strategy}
    item = dict(
        receipt(),
        status="ok",
        model="future",
        policy=params,
        next=order["entry"],
        candidate=order,
        priced=[order],
    )

    def check(day):
        return validate({"options": item}, "588000", 0, params, expected_end=day)

    assert check(date(2026, 12, 25)) == item
    with pytest.raises(Rejected, match="stale_source"):
        check(date(2026, 12, 28))
    order["sell"] = order["buy"]
    with pytest.raises(Rejected):
        check(None)


def test_quote_cannot_be_a_replay_or_sell_unowned_etf(tmp_path, monkeypatch):
    runner = ExportRunner(tmp_path, tmp_path, tmp_path)
    monkeypatch.setattr(runner, "_verify_installation", lambda: None)
    params = {"exposure": 200000, "shock": 0.1, "loss": 0.05}
    rows = [
        {"strategy": k, "expiry": "2027-01-27", "tested": 0, "meets": False}
        for k in ("collar", "covered_call", "protective_put", "bull_call", "bear_call")
    ]
    rows[0].update(
        tested=1,
        n=1,
        meets=True,
        codes=["12345678", "87654321"],
        debit=150,
        limit=200,
        stress=-9950,
        coverage=0.8,
        cost=12,
        upside_cost=500,
    )
    item = {
        "operation": "protect",
        "mode": "quote",
        "symbol": "510300",
        "status": "ok",
        "params": params,
        "locked": 10000,
        "spot": 4,
        "rows": rows,
        "end": "2026-12-25",
        "gaps": [],
    }

    def invoke(argv, deadline, cancelled):
        assert argv[:3] == ["options", "protect", "510300"]
        assert json.loads(Path(argv[4]).read_text()) == {
            "params": params,
            "mode": "quote",
            "locked": 10000,
        }
        Path(argv[6]).write_text(json.dumps({"options": item}))
        Path(argv[8]).write_text("# 510300 2026-12-25", encoding="utf8")
        return 0, b""

    monkeypatch.setattr(runner, "_run", invoke)

    def get():
        return query(runner, "510300", params, operation="protect", locked=10000)[0]

    assert get() == item
    for key, bad in (
        ("mode", "history"),
        ("locked", 0),
        ("params", {}),
        ("rows", rows[:-1]),
    ):
        old = item[key]
        item[key] = bad
        with pytest.raises(Rejected):
            get()
        item[key] = old
    for key, bad in (("n", 2), ("meets", False), ("codes", []), ("tested", 0)):
        old = rows[0][key]
        rows[0][key] = bad
        with pytest.raises(Rejected):
            get()
        rows[0][key] = old
