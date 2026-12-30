import hashlib
import json
from datetime import datetime, timezone

import pytest
from jsonschema import ValidationError

from src.valuation import Rejected
from src.valuation.contracts import read_package, read_receipt, result, validate_request
from src.valuation.identity import identify, resolve
from src.valuation.snapshots import select


def test_snapshot_checks_text_and_json_separately_and_rejects_conflicts(tmp_path):
    from src.valuation.contracts import _check_cached_sources

    row = {"url": "https://example.org/filing", "sha256": "a" * 64}
    text = dict(row, response_type="text", sha256="b" * 64)
    _check_cached_sources(tmp_path, [row, text, dict(row)])
    with pytest.raises(Rejected, match="stale_source"):
        _check_cached_sources(tmp_path, [row, dict(row, sha256="c" * 64)])
    key = hashlib.sha256((row["url"] + "?{}").encode()).hexdigest()[:24]
    (tmp_path / (key + "-text.cache.json")).write_text(json.dumps({"meta": row}))
    _check_cached_sources(tmp_path, [row])
    with pytest.raises(Rejected, match="stale_source"):
        _check_cached_sources(tmp_path, [text])


def test_missing_filing_identifies_period_in_completion(package, now):
    from src.valuation.completion import _summary
    from src.valuation.contracts import _admit

    env = json.loads((package / "envelope.json").read_bytes())
    raw = json.loads((package / "bundle.json").read_bytes())
    target = raw["target"]
    latest = max(target["years"], key=lambda row: row["period_end"])
    latest["filing_date"] = None
    target["source_notes"] = {"provider": "eastmoney_hk_statements"}
    with pytest.raises(Rejected, match="stale_source") as caught:
        _admit(env, raw, now)
    text = _summary({"state": "failed", "error": caught.value.error})
    assert latest["period_end"] in text and "港交所" in text and "披露日" in text
    assert "股本" not in text


@pytest.mark.parametrize(
    "change",
    [
        {"op": "delete"},
        {"job_id": "x"},
        {"product": "etf"},
        {"refresh": 1},
        {"refresh": "false"},
        {"symbols": []},
        {"symbols": ["x"] * 2},
        {"symbols": list("ABCDEF")},
        {"symbols": [1]},
        {"scenarios": ["other"]},
        {"scenarios": ["low", "low"]},
        {"hurdles": [True]},
        {"hurdles": [0.07, 0.070]},
        {"hurdles": [float("nan")]},
        {"owner": "x"},
        {"chat": "x"},
        {"sender": "x"},
        {"route": "x"},
        {"command": "x"},
        {"path": "x"},
        {"op": "status", "job_id": "x"},
    ],
)
def test_reject_request(change):
    with pytest.raises(Rejected, match="invalid_request|product_unsupported"):
        validate_request({"op": "get", "symbols": ["601318"], **change})


def test_defaults_and_outputs():
    assert validate_request({"op": "get", "symbols": ["601318"]}) == {
        "op": "get",
        "product": "stock",
        "refresh": False,
        "symbols": ["601318"],
    }
    for op in ("status", "cancel"):
        assert validate_request({"op": op, "job_id": "j"})["op"] == op
    with pytest.raises(ValidationError):
        result("r", "running", {})
    with pytest.raises(Rejected):
        result("r", "ready", {"items": [{"state": "ready"}]})


@pytest.mark.parametrize(
    "symbol",
    [
        "../x",
        "--refresh",
        "a;b",
        "601318.SZ",
        "a/b",
        r"a\b",
        " 601318",
        "X\n",
        "１２３",
    ],
)
def test_reject_symbol(symbol):
    with pytest.raises(Rejected):
        resolve(symbol)


def test_identity():
    assert identify("brkb")["candidates"] == ["BRK-B"]
    assert resolve("brk.b") == resolve("BRK-B")
    assert resolve("BRK-B")["currency"] == "USD"
    assert resolve("00883")["symbol"] == "0883.HK"
    assert resolve("601318.SH") == resolve("601318")
    for code in ["510880", "508001", "SPY"]:
        assert identify(code)["error"]["code"] == "product_unsupported"


def test_receipt(receipt):
    line = json.dumps(receipt).encode()
    assert read_receipt(0, line + b"\n", "601318.SS") == receipt
    for rc, data in [
        (1, line),
        (0, b""),
        (0, line + b"\n" + line),
        (0, b"\xff"),
        (0, b"{}"),
        (0, line.replace(b"true", b"false")),
    ]:
        with pytest.raises(Rejected):
            read_receipt(rc, data, "601318.SS")
    with pytest.raises(Rejected, match="identity_mismatch"):
        read_receipt(0, line, "BRK-A")


def test_matrix(package, receipt, now):
    env, _, gaps = read_package(package, receipt, now)
    assert not gaps
    view = {
        "grid": env["hurdles"]["grid"],
        "scenarios": env["stock"]["scenarios"],
        "gaps": [],
    }
    item = select(view, {"scenarios": ["base"], "hurdles": [0.07, 0.08]})
    assert item["state"] == "partial"
    assert item["scenarios"]["base"]["hurdle_prices_quote"] == {
        "0.07": 154.5181729824904,
        "0.08": None,
    }
    assert item["error"]["code"] == "hurdle_missing"
    assert select(view, {})["state"] == "ready"


@pytest.mark.parametrize(
    "change",
    [
        "markdown",
        "raw",
        "missing",
        "extra",
        "traversal",
        "version",
        "schema",
        "etf",
        "reit",
        "wrong_class",
        "currency",
        "date",
        "future",
        "stale",
        "refresh_failed",
        "sources",
        "shares",
        "duplicate",
        "projection",
        "engine",
        "bad_utf8",
        "duplicate_json",
        "hash",
        "quote",
        "fx",
    ],
)
def test_reject_bad_package(change, package, receipt, now):
    path = package / "envelope.json"
    original = package / "bundle.json"
    env = json.loads(path.read_bytes())
    raw = json.loads(original.read_bytes())
    digest = None
    if change == "markdown":
        (package / "report.md").write_bytes(b"bad")
    if change == "missing":
        (package / "report.md").unlink()
    if change == "extra":
        (package / "extra").touch()
    if change == "traversal":
        env["artifacts"]["raw"]["path"] = "../bundle.json"
    if change == "version":
        env["producer_version"] = "1.4.0"
    if change == "schema":
        env["schema"] = "xborder.export/0"
    if change in ("etf", "reit"):
        env["product"] = change
    if change == "wrong_class":
        receipt["symbol"] = "BRK-A"
    if change == "currency":
        env["currency"] = "USD"
    if change == "date":
        env["quote_as_of"] = raw["target"]["current_price_date"] = "2026-12-10"
    if change == "future":
        raw["target"]["years"][0]["filing_date"] = "2027-01-01"
    if change in ("stale", "refresh_failed"):
        env["sources"][0][change] = raw["cache_manifest"][0][change] = True
    if change == "sources":
        raw["cache_manifest"][0]["url"] = "invalid"
    if change == "shares":
        raw["target"]["valuation_shares"] = 0
    if change == "engine":
        raw["engine_version"] = "1.5.0"
    if change == "fx":
        raw["currency_basis"]["cny_per_unit"]["CNY"] = 0
    if change == "duplicate":
        for sc in (env["stock"]["scenarios"], raw["valuations"]):
            sc["base"]["hurdle_prices_quote"]["0.070"] = 1
    if change == "projection":
        env["stock"]["scenarios"]["base"]["hurdle_prices_quote"]["0.07"] = 1
    if change == "quote":
        raw["target"]["current_price"] = 0
    original.write_text(json.dumps(raw), encoding="utf8")
    env["artifacts"]["raw"]["sha256"] = hashlib.sha256(
        original.read_bytes()
    ).hexdigest()
    if change == "raw":
        original.write_bytes(b"bad")
    path.write_bytes(json.dumps(env).encode())
    if change == "bad_utf8":
        path.write_bytes(b"\xff")
    if change == "duplicate_json":
        path.write_bytes(b'{"schema":"other",' + path.read_bytes()[1:])
    if change == "hash":
        digest = "f" * 64
    with pytest.raises(Rejected):
        read_package(package, receipt, now, digest)


def test_session_close_across_markets():
    from src.data.market_calendar import resolve_market_data_cutoff

    now = datetime(2026, 12, 11, 9, tzinfo=timezone.utc)
    assert [
        resolve_market_data_cutoff(
            resolve(s)["quote_code"], now.date(), as_of=now
        ).effective_end.day
        for s in ("601318", "BRK-B")
    ] == [11, 10]


def test_published_refusal_is_not_a_price(package, receipt, now):
    original = package / "bundle.json"
    path = package / "envelope.json"
    env = json.loads(path.read_bytes())
    raw = json.loads(original.read_bytes())
    raw["valuations"] = {}
    raw["charts"]["semantics"] = {"value_kind": "unavailable", "comparable": False}
    raw["model_failure"] = ["已暂停估价：没有通过身份/口径校验的股本"]
    raw["valuation_basis"] = "unavailable"
    env["stock"].update(
        scenarios={},
        model_failure=raw["model_failure"],
        value_kind="unavailable",
        valuation_basis="unavailable",
    )
    original.write_bytes(json.dumps(raw).encode())
    env["artifacts"]["raw"]["sha256"] = hashlib.sha256(
        original.read_bytes()
    ).hexdigest()
    path.write_bytes(json.dumps(env).encode())
    with pytest.raises(Rejected):
        read_package(package, receipt, now)
    receipt["status"] = "unvalued"
    _, _, gaps = read_package(package, receipt, now)
    assert gaps == ["unvalued", *raw["model_failure"]]
    item = select({"grid": [], "scenarios": {}, "gaps": gaps}, {})
    assert item["state"] == "unvalued" and not item["scenarios"]
