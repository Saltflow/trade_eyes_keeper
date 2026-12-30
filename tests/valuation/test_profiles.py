"""Reduced P4a exports from 2026-12-13. No engine or live data needed."""

import gzip
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from src.interactive.assistant.valuation_tools import (
    _authorize,
    _authorize_assumption,
    assumption_schema,
)
from src.valuation import Rejected
from src.valuation.contracts import read_package, read_receipt
from src.valuation.profiles import (
    EXPORT,
    FIELD,
    PROFILE,
    SCENARIOS,
    build_profile,
    digest,
    verify_capabilities,
)
from src.valuation.report_view import build_view

HERE = Path(__file__).parent / "oil"
NOW = datetime(2026, 12, 13, 3, tzinfo=timezone.utc)
TEXT = "现在按公司实现油价 50 USD/bbl 试算 00883 估值"
PRICE = {
    "field": FIELD,
    "value": 50,
    "unit": "USD/bbl",
    "scenarios": list(SCENARIOS),
    "period": "explicit_forecast",
}
ARGS = {"op": "evaluate", "symbol": "00883", "overrides": [PRICE]}
HASH = "bd7b66dc8bbde8468949cd802625c85540522c88152998224c6d28c0cdb82d2c"


def _fixture(name="v2-50"):
    return json.loads(gzip.decompress((HERE / (name + ".json.gz")).read_bytes()))


def _write(folder, env, raw, md):
    folder.mkdir(exist_ok=True)
    for key, body in (
        ("raw", json.dumps(raw, ensure_ascii=False, separators=(",", ":"))),
        ("markdown", md),
    ):
        artifact = env["artifacts"][key]
        data = body.encode()
        (folder / artifact["path"]).write_bytes(data)
        artifact["sha256"] = hashlib.sha256(data).hexdigest()
    (folder / "envelope.json").write_bytes(json.dumps(env).encode())


def _caps():
    caps = json.loads((HERE / "capabilities.json").read_bytes())
    docs = HERE.parents[2] / "docs/design"
    caps["schemas"] = {
        PROFILE: json.loads((docs / "xborder_profile_v1.schema.json").read_bytes()),
        EXPORT: json.loads((docs / "xborder_export_v2.schema.json").read_bytes()),
    }
    return caps


@pytest.mark.parametrize(
    "bad",
    [
        {"op": "run"},
        {"symbol": "../00883"},
        {"symbol": "510880"},
        {"path": "file"},
        {"owner": "me"},
        {"command": "report --driver"},
        {"profile_id": "x"},
        {"refresh": True},
        {"overrides": []},
        {"overrides": [PRICE, PRICE]},
        {"overrides": "invalid"},
        *[
            {"overrides": [dict(PRICE, **change)]}
            for change in [
                {"unit": "CNY/bbl"},
                {"field": "price_factor"},
                {"period": "tail"},
                {"value": float("nan")},
                {"value": float("inf")},
                {"value": True},
                {"value": -1},
                {"value": 10**400},
                {"value": 2**53 + 1},
                {"value": "50"},
                {"source": "user_explicit"},
                {"scenarios": ["base"]},
                {"scenarios": ["low", "base", "base"]},
                {"scenarios": ["low", "base", "other"]},
                {"mode": "relative"},
                {"path": "x"},
            ]
        ],
    ],
)
def test_closed_assumption(bad):
    with pytest.raises(Rejected):
        build_profile(dict(ARGS, **bad))


@pytest.mark.parametrize(
    ("version", "model"),
    [
        ("1.8.0", "8a22c11f3d9c4784"),
        ("1.8.1", "8a22c11f3d9c4784"),
        ("2.0.0", "8a22c11f3d9c4784"),
        ("1.8.0", "e155ee155ee155ee"),
    ],
)
def test_capabilities_follow_contract_not_release(runner, monkeypatch, version, model):
    caps = dict(_caps(), producer_version=version, model_version=model)
    verify_capabilities(caps, version)
    (runner.engine / "xborder/__init__.py").write_text(f'__version__="{version}"')
    monkeypatch.setattr(runner, "_run", lambda *_: (0, json.dumps(caps).encode()))
    assert runner.check_capabilities() == model
    with pytest.raises(Rejected, match="profile_unsupported"):
        verify_capabilities(caps, "different")
    caps["unit"] = "ratio"
    with pytest.raises(Rejected, match="profile_unsupported"):
        runner.check_capabilities()


@pytest.mark.parametrize("field", ["producer_version", "model_version"])
@pytest.mark.parametrize("invalid", [None, "", "  ", True, 123, []])
def test_capability_identifiers_are_nonempty_strings(field, invalid):
    with pytest.raises(Rejected, match="profile_unsupported"):
        verify_capabilities(dict(_caps(), **{field: invalid}))


def test_schema_and_capabilities():
    assert assumption_schema()["function"]["name"] == "valuation_assumption"
    assert digest(build_profile(ARGS)) == HASH
    assert (
        digest(build_profile(dict(ARGS, overrides=[dict(PRICE, value=50.0)]))) == HASH
    )
    assert (
        build_profile(dict(ARGS, overrides=[dict(PRICE, value=0)]))["overrides"][0][
            "value"
        ]
        == 0
    )
    caps = _caps()
    verify_capabilities(caps)
    for key in (
        "capability_version",
        "field",
        "period",
        "tail_policy",
        "schema_sha256",
        "scenarios",
        "schemas",
    ):
        with pytest.raises(Rejected, match="profile_unsupported"):
            verify_capabilities(dict(caps, **{key: None}))
    caps["schemas"][PROFILE]["additionalProperties"] = True
    with pytest.raises(Rejected, match="profile_unsupported"):
        verify_capabilities(caps)


def test_new_model_can_be_saved_and_audited_without_rebinding(jobs, tmp_path):
    env, raw, md, receipt = _fixture()
    model = "e155ee155ee155ee"
    raw["engine_version"] = "2.0.0"
    receipt["producer_version"] = env["producer_version"] = raw["engine_version"]
    bench = raw["workbench"]
    for data in (
        env["stock"], env["profile_audit"], raw["profile_audit"], bench["recipe"]
    ):
        data["model_version"] = model
    bench["result_id"] = digest(bench["recipe"])
    folder = tmp_path / "new-model"
    _write(folder, env, raw, md)
    profiles = jobs.snapshots.profiles
    args = ("owner", "msg", "req", TEXT, "evaluate", build_profile(ARGS))
    saved = profiles.save(*args, model_version=model)
    loaded = profiles.load("owner", saved["profile_id"])
    assert loaded["model_version"] == model
    assert read_package(folder, receipt, NOW, profile=loaded["requested"])[0] == env
    with pytest.raises(Rejected, match="profile_mismatch"):
        profiles.save(*args, model_version="different")


@pytest.mark.parametrize(
    "text",
    [
        "现在按油价50 USD/bbl 估值00883",
        "00883按公司实现油价50估值",
        "00883实现油价50港币/桶估值",
        "现在按实现油价150 USD/bbl估值00883",
        "现在按实现油价50.5 USD/bbl估值00883",
        "现在按实现油价50 USD/bbl估值600938",
        "00883达到实现油价50 USD/bbl的时候估值",
        "00883实现油价50 USD/bbl 只保存配方",
        "00883按Brent实现油价50 USD/bbl估值",
        "不要" + TEXT,
        TEXT + "或60美元/桶",
        TEXT + "，只改基准情景",
        TEXT + "，只估第一年",
        TEXT + "，只覆盖base",
        TEXT + "，不用现在估",
        TEXT + "，等到明天再估",
        TEXT + "，仅低情景",
        TEXT + "，不需要试算",
    ],
)
def test_no_inferred_authority(text):
    with pytest.raises(Rejected):
        _authorize_assumption(ARGS, text)
    with pytest.raises(Rejected):
        _authorize({"op": "get", "symbols": ["00883"], "refresh": False}, text)


def test_authority():
    _authorize_assumption(ARGS, TEXT)
    _authorize_assumption(ARGS, "请按实现油价为50.00美元/桶试算0883.HK")
    _authorize_assumption(
        dict(ARGS, op="prepare_profile"), "只准备配方 00883 实现油价50美元/桶"
    )
    with pytest.raises(Rejected):
        _authorize_assumption(dict(ARGS, op="prepare_profile"), TEXT)


@pytest.mark.parametrize(
    "change",
    [
        "no_request",
        "different_request",
        "different_symbol",
        "receipt",
        "version",
        "env_only",
        "raw_only",
        "hash",
        "partial",
        "duplicate",
        "wrong_anchor",
        "wrong_ref",
        "no_source",
        "wrong_unit",
        "label_only",
        "effective",
        "default",
        "factor",
        "parameter",
        "rows",
        "price",
        "cash",
        "trace",
        "period",
        "terminal",
        "model",
        "markdown",
        "warning",
        "missing_valuation",
        "wrong_delta",
        "tail",
        "stale_cash",
        "levy",
        "altered_default",
    ],
)
def test_tampered_rehashed_package(change, tmp_path):
    env, raw, md, receipt = _fixture()
    # This legacy capture predates producer-bound receipts. Bind the original
    # package before independently altering and rehashing its artifacts.
    _write(tmp_path, env, raw, md)
    receipt["envelope_sha256"] = hashlib.sha256(
        (tmp_path / "envelope.json").read_bytes()
    ).hexdigest()
    assert read_package(tmp_path, receipt, NOW, profile=build_profile(ARGS))[0] == env
    profile = build_profile(ARGS)
    audit = env["profile_audit"]
    if change == "env_only":
        audit["effective_overrides"][0]["requested_value"] = 40
    elif change == "raw_only":
        raw["profile_audit"]["model_version"] = "other"
    else:
        raw["profile_audit"] = audit
    records = audit["effective_overrides"]
    entry = records[-1]
    bench = raw["workbench"]
    projection = raw["driver_model"]["projections"]["high"]
    bridge = projection["bridge"]
    if change == "no_request":
        profile = None
    if change == "different_request":
        profile["overrides"][0]["value"] = 51
    if change == "different_symbol":
        profile["symbol"] = "600938"
    if change == "receipt":
        receipt.pop("profile_hash")
    if change == "version":
        receipt["producer_version"] = "1.5.1"
    if change == "hash":
        audit["profile_hash"] = "0" * 64
    if change == "partial":
        records.pop()
    if change == "duplicate":
        records[-1] = records[0]
    if change == "wrong_anchor":
        entry["anchor_value"] = 50
    if change == "wrong_ref":
        entry["raw_ref"] = records[0]["raw_ref"]
    if change == "no_source":
        entry["anchor_source"] = " "
    if change == "wrong_unit":
        entry["unit"] = "USD"
    if change == "effective":
        entry["effective_value"] = 49
    if change == "default":
        entry["original_value"] = 50
    if change == "factor":
        entry["conversion_factor"] = 50
    if change == "parameter":
        bridge["parameter_path"][3]["price_factor"] = 50
    if change == "rows":
        bridge["operating_path"].pop()
    if change == "price":
        bridge["operating_path"][-1]["price"] = 50 * 66.47
    if change == "cash":
        raw["valuations"]["base"]["years"][0]["fcf"] += 1
    if change == "trace":
        bench["traces"]["low"]["years"][0]["pv"]["0.07"] += 1
    if change == "period":
        entry["period_end"] = "2033-12-31"
    if change == "terminal":
        bench["traces"]["high"]["terminal_pv"]["0.07"] += 1
    if change == "model":
        audit["model_version"] = "other"
    if change == "markdown":
        md = md.replace("50 USD/bbl", "51 USD/bbl")
    if change == "warning":
        receipt["warnings"] = []
    if change == "missing_valuation":
        raw["valuations"].pop("low")
    if change == "tail":
        bridge["oil_reserves"]["tail_unit_cash_cny_boe"] += 1
    if change == "label_only":
        default = _fixture("v1")[1]
        raw.update(driver_model=default["driver_model"], workbench=default["workbench"])
        raw["driver_model"]["overrides"] = [
            f"{s}.price_factor={entry['conversion_factor']:g}" for s in SCENARIOS
        ]
    if change == "altered_default":
        bench["defaults"]["high"]["price_factor"] = 1
        for entry in records:
            if entry["scenario"] == "high":
                entry["original_value"] = entry["anchor_value"]
        md = md.replace("high 77.718", "high 66.47")
    if change in ("wrong_delta", "stale_cash", "levy"):
        row = bridge["operating_path"][0]
        bridge["oil_reserves"]["rows"][0] = bench["traces"]["high"]["years"][0][
            "calculation"
        ] = row
        if change == "wrong_delta":
            row["oil_delta"] = 0
        elif change == "levy":
            row["levy_delta"] += 1
            row["oil_delta"] += 1
        else:
            row["fcf"] += 1e6
            row["upstream_cash"] += 1e6
            raw["valuations"]["high"]["years"][0]["fcf"] = projection["years"][0][
                "fcf"
            ] = row["fcf"]
    _write(tmp_path, env, raw, md)
    with pytest.raises(Rejected):
        read_package(tmp_path, receipt, NOW, profile=profile)


def test_refusal(tmp_path):
    env, raw, md, receipt = _fixture()
    raw.update(valuations={}, valuation_basis="unavailable", model_failure=["拒估"])
    raw["charts"]["semantics"].update(value_kind="unavailable", comparable=False)
    env["stock"].update(
        scenarios={},
        valuation_basis="unavailable",
        model_failure=["拒估"],
        value_kind="unavailable",
    )
    receipt["status"] = "unvalued"
    _write(tmp_path, env, raw, md)
    _, _, gaps = read_package(tmp_path, receipt, NOW, profile=build_profile(ARGS))
    assert gaps == ["unvalued", "拒估"]


def test_profile_does_not_cross_disclosure_revision(runner, monkeypatch):
    caps = dict(_caps(), producer_version="1.7.2", model_version="6abb74baff03a1d3")

    def run(args, *unused):
        assert args == ["export-capabilities"]
        return 0, json.dumps(caps).encode()

    monkeypatch.setattr(runner, "_run", run)
    assert runner.check_capabilities() == caps["model_version"]
    with pytest.raises(Rejected, match="profile_mismatch"):
        runner.export(
            "0883.HK", uuid4().hex, False, time.monotonic() + 10, lambda: False,
            profile=build_profile(ARGS), profile_version="823fd80c68fda2fc",
        )


def test_profile_receipt_must_match_advertised_producer(runner, monkeypatch):
    caps = dict(_caps(), producer_version="2.0.0")
    receipt = _fixture()[3]
    responses = iter([caps, receipt])
    monkeypatch.setattr(
        runner, "_run", lambda *_: (0, json.dumps(next(responses)).encode())
    )
    with pytest.raises(Rejected, match="version_mismatch"):
        runner.export(
            "0883.HK", uuid4().hex, False, time.monotonic() + 10, lambda: False,
            profile=build_profile(ARGS), profile_version=caps["model_version"],
        )


def test_host_only_file_and_failure(runner, monkeypatch):
    with pytest.raises(Rejected, match="profile_unsupported"):
        runner.check_capabilities()
    seen = []

    def run(args, *unused):
        if args == ["export-capabilities"]:
            return 0, json.dumps(_caps()).encode()
        assert args[:3] == ["export", "0883.HK", "--json"] and args[-2] == "--profile"
        path = Path(args[-1])
        assert not path.is_relative_to(Path(args[3]).parent)
        assert json.loads(path.read_bytes()) == build_profile(ARGS)
        seen.append(path)
        return 0, json.dumps(_fixture("v1")[3]).encode()

    monkeypatch.setattr(runner, "_run", run)
    with pytest.raises(Rejected, match="profile_mismatch"):
        runner.export(
            "0883.HK",
            uuid4().hex,
            False,
            time.monotonic() + 10,
            lambda: False,
            profile=build_profile(ARGS),
        )
    assert len(seen) == 1 and not seen[0].exists()
    failure = _fixture("v1")[3]
    failure.update(
        status="error",
        published=False,
        artifacts=None,
        error_code="unit_mismatch",
        message="private",
    )
    with pytest.raises(Rejected, match="unit_mismatch"):
        read_receipt(2, json.dumps(failure).encode(), "0883.HK", profile_hash=HASH)


def test_fixed_roundtrip(jobs, runner, monkeypatch):
    monkeypatch.setattr("src.valuation.snapshots.utcnow", lambda: NOW)
    monkeypatch.setattr("src.valuation.jobs.utcnow", lambda: NOW)
    model = _caps()["model_version"]
    profiles = jobs.snapshots.profiles

    def save(message="m", text=TEXT):
        return profiles.save(
            "owner", message, "req", text, "evaluate", build_profile(ARGS),
            model_version=model,
        )

    saved = save()
    assert save() == saved
    with pytest.raises(Rejected):
        save(text="changed")
    with pytest.raises(Rejected):
        profiles.load("other", saved["profile_id"])
    exports = []

    def export(symbol, snapshot, *unused, profile=None, profile_version=None):
        assert profile_version == (model if profile else None)
        assert symbol == "0883.HK"
        exports.append(profile)
        env, raw, md, receipt = _fixture("v2-50" if profile else "v1")
        if len(exports) == 3:
            raw["driver_model"]["projections"]["low"]["bridge"]["parameter_path"][0][
                "price_factor"
            ] = 50
        _write(runner.root / snapshot, env, raw, md)
        return receipt

    runner.root.mkdir()
    monkeypatch.setattr(runner, "export", export)
    get = {"op": "get", "symbols": ["00883"]}
    default = jobs.query("owner", "r", get, "m")
    reply = jobs.query("owner", "r", get, "m", profile_id=saved["profile_id"])
    assert reply["state"] == default["state"] == "ready"
    status = jobs.query(
        "owner", "r", {"op": "status", "job_id": reply["job_id"]}, "later"
    )
    assert status == reply
    data = reply["data"]
    assert data["profile_hash"] == HASH and len(data["effective_overrides"]) == 21
    assert all(e["effective_value"] == 50 for e in data["effective_overrides"])
    fixed = data["items"][0]
    old = default["data"]["items"][0]
    for item, prices in [
        (old, [20.5597, 30.7071, 37.2875]),
        (fixed, [13.7937, 18.7588, 19.8187]),
    ]:
        assert [
            round(item["scenarios"][s]["hurdle_prices_quote"]["0.07"], 4)
            for s in SCENARIOS
        ] == prices
    again = jobs.query("owner", "r", get, "again")["data"]["items"][0]
    assert again["cache_hit"] and again["snapshot_id"] == old["snapshot_id"]
    inputs = {}
    view = jobs.snapshots.by_id(
        "owner", fixed["snapshot_id"], runner.fingerprint(), NOW, report_inputs=inputs
    )
    report = build_view("report", view, **inputs)
    assert "50 USD/bbl" in report["summary"] and HASH in str(report["panels"])
    failure = jobs.query("owner", "r", get, "bad", profile_id=save("bad")["profile_id"])
    assert failure["error"]["code"] == "override_not_applied"
    with jobs.store.connection() as db:
        assert db.execute("SELECT count(*) FROM valuation_snapshots").fetchone()[0] == 2
        row = db.execute(
            "SELECT * FROM valuation_snapshots WHERE id=?", (fixed["snapshot_id"],)
        ).fetchone()
        assert json.loads(row["receipt"])["profile_hash"] == HASH
        assert (
            json.loads(row["evidence"])["effective_overrides"]
            == data["effective_overrides"]
        )
    assert jobs.snapshots.recover("owner", row["run"])["profile_hash"] == HASH
    assert exports == [None, build_profile(ARGS), build_profile(ARGS)]
