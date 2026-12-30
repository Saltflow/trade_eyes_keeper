"""Replay the full XBorder 1.7.1 BRK.B package exported on 2026-12-13."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from src.interactive.assistant.valuation_tools import invoke
from src.interactive.assistant.valuation_trigger_tools import _rule
from src.notification.valuation_context import valuation_html, valuation_summary
from src.triggers.facts import FactSnapshot, FactValue
from src.triggers.store import TriggerStore
from src.valuation import Rejected, reference
from src.valuation.artifacts import sha
from src.valuation.contracts import read_package, read_receipt
from src.valuation.reports import scope_for
from src.valuation.triggers import ValuationTriggers
from tests.valuation.reference_fixture import copy_reference, receipt_data

SCOPE = scope_for("chat", "alice")
FIELD = "quotes.BRK-B.last"


@pytest.fixture
def now():
    return datetime(2026, 12, 13, 12, tzinfo=timezone.utc)


@pytest.fixture
def receipt():
    return receipt_data()


@pytest.fixture
def package(tmp_path):
    return copy_reference(tmp_path / "package")


@pytest.fixture
def item(jobs, monkeypatch, now):
    for module in ("artifacts", "reports"):
        monkeypatch.setattr(f"src.valuation.{module}.utcnow", lambda: now)
    response = jobs.query(SCOPE, "r", {"op": "get", "symbols": ["BRK.B"]}, "m")
    assert response["state"] == "ready", response
    return response["data"]["items"][0]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema", "xborder.export/1"),
        ("reference", 1),
        ("status", "unvalued"),
        ("producer_version", " "),
        ("producer_version", 174),
    ],
)
def test_receipt_identity(receipt, field, value):
    with pytest.raises(Rejected):
        read_receipt(0, json.dumps({**receipt, field: value}).encode(), "BRK-B")


@pytest.mark.parametrize("version", ["1.6.0", "1.7.4", "1.8.0", "2.0.0"])
def test_reference_receipt_keeps_engine_binding(receipt, version):
    data = json.dumps(dict(receipt, producer_version=version)).encode()
    assert read_receipt(0, data, "BRK-B", version=version)["reference"] is True
    with pytest.raises(Rejected, match="version_mismatch"):
        read_receipt(0, data, "BRK-B", version="1.7.1")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema", "xborder.export/1"),
        ("price", None),
        ("price", 0),
        ("currency", "HKD"),
        ("unit", "USD/份"),
        ("source", "etf_metrics"),
        ("as_of", "2026-12-14"),
        ("quote_as_of", "2026-12-10"),
        ("quote_as_of", None),
        ("quality.grade", "A"),
        ("quality.reference", False),
        ("quality.reject_if", []),
        ("quality.limitations", ["其他"]),
        ("quality.sources", []),
        ("quality.selected_route", "official_nav"),
        ("scenarios.low.rate", 0.07),
        ("scenarios.base.price", False),
        ("scenarios.high.price", 1),
        ("scenarios.low.basis", "official_nav"),
        ("scenarios.low.buy_price_quote", 1),
        ("scenarios.base.rate", None),
        ("scenarios.high", {}),
        ("artifacts.raw.path", "../bundle.json"),
        ("artifacts.markdown.sha256", "a" * 64),
    ],
)
def test_reject_invalid_reference(package, receipt, now, field, value):
    path = package / "envelope.json"
    env = json.loads(path.read_bytes())
    obj = env
    *parts, key = field.split(".")
    for part in parts:
        obj = obj[part]
    obj[key] = value
    path.write_bytes(json.dumps(env).encode())
    with pytest.raises(Rejected):
        read_package(package, receipt, now)


def test_raw_evidence_and_freshness(package, receipt, now):
    with pytest.raises(Rejected, match="stale_source"):
        read_package(package, receipt, now - timedelta(minutes=10))
    with pytest.raises(Rejected, match="stale_source"):
        read_package(package, receipt, now + timedelta(days=2))
    path = package / "bundle.json"
    raw = json.loads(path.read_bytes())
    raw["scenarios"]["low"]["rate"] = 0.07
    path.write_bytes(json.dumps(raw).encode())
    envelope = package / "envelope.json"
    env = json.loads(envelope.read_bytes())
    env["artifacts"]["raw"]["sha256"] = sha(path.read_bytes())
    envelope.write_bytes(json.dumps(env).encode())
    with pytest.raises(Rejected, match="invalid_package"):
        read_package(package, receipt, now)


def test_cached_query_and_rate_conflicts(item, jobs, package):
    env = json.loads((package / "envelope.json").read_bytes())
    assert item["reference"] and item["value_kind"] == "reference"
    assert item["scenarios"] == env["scenarios"]
    assert item["quality"] == env["quality"]
    assert item["identity"]["symbol"] == "BRK-B"
    assert not any(
        k in json.dumps(item)
        for k in ("buy_price_quote", "hurdle_prices_quote", "grid")
    )
    for name in (["low"], ["low", "base"], ["base"]):
        result = jobs.query(
            SCOPE,
            "r",
            {"op": "get", "symbols": ["BRK-B"], "scenarios": name, "hurdles": [0.07]},
            str(name),
        )
        view = result["data"]["items"][0]
        assert view["cache_hit"]
        if name == ["base"]:
            assert result["state"] == "ready" and list(view["scenarios"]) == name
        else:
            assert result["state"] == "needs_clarification"
            assert "悲观=9%、基准=7%、乐观=5%" in result["data"]["question"]
            assert view["scenarios"]["low"]["rate"] == 0.09


def test_get_cannot_drop_user_rate(item, jobs):
    # A model that omits the requested hurdle still cannot authorize a low 7% price.
    bot = Mock(valuation=jobs)
    context = {
        "id": "turn",
        "sender": "alice",
        "chat": "chat",
        "message_id": "query",
        "original_text": "BRK.B 估值，悲观和基准 7%",
    }
    bot._turn_context.current = context
    bot._active_turns = {"turn": context}
    reply = invoke(bot, "chat", "alice", {"op": "get", "symbols": ["BRK.B"]})
    assert reply["state"] == "needs_clarification"
    assert context["valuation_failure"] == reply["error"]
    assert "悲观=9%、基准=7%、乐观=5%" in reply["data"]["question"]


def test_reference_archive_and_delivery(item, jobs, package):
    api = jobs.reports
    api.allowed = lambda chat: True
    api.transport = Mock(return_value={"status": "delivered"})
    reply = api.query(
        "chat",
        "alice",
        "draft",
        {"op": "prepare", "snapshot_id": item["snapshot_id"], "include_html": True},
        "r",
    )
    assert reply["state"] == "requires_confirmation", reply
    data = reply["data"]
    assert not data["thumbnail"] and not data["include_html"]
    assert [a["name"] for a in data["attachments"]] == ["report.md"]
    assert data["quality"] == item["quality"]
    assert reference.NOTICE in data["preview"]
    for text in item["quality"]["limitations"] + item["quality"]["reject_if"]:
        assert text in data["preview"]
    _, files, _ = api.archive.read(SCOPE, data["report_id"])
    assert set(files) == {"report.md", "view.json"}
    assert "panels" not in json.loads(files["view.json"])
    assert files["report.md"] == (package / "report.md").read_bytes()
    token = data["confirmation_token"]
    assert api.activate("chat", "alice", "draft", token)
    delivery = api.confirm("chat", "alice", "send", sha(token.encode()), "confirm")
    assert delivery["state"] == "delivered", delivery
    assert api.transport.call_args.args[1:3] == ("report.md", files["report.md"])
    history = api.query(
        "chat",
        "alice",
        "again",
        {"op": "resend_preview", "report_id": data["report_id"]},
        "r",
    )
    assert history["data"]["attachments"] == data["attachments"]


def test_reference_rule_and_hit(item, jobs, tmp_path, now, monkeypatch):
    for key in ("SKIP_NOTIFICATIONS", "SKIP_FEISHU"):
        monkeypatch.delenv(key, raising=False)
    store = TriggerStore(tmp_path / "trigger.db")
    cfg = {"notification": {"feishu": {"enabled": True}}}
    # Controlled boundary observation for an offline hit, no external dispatch.
    fact = FactValue(
        value=item["scenarios"]["low"]["price"],
        status="available",
        as_of=now,
        observed_at=now,
        security="BRK-B",
        currency="USD",
        source="fixture",
    )
    api = ValuationTriggers(
        store,
        jobs,
        lambda: cfg,
        clock=lambda: now,
        fact_loader=lambda *a, **kw: FactSnapshot(now, now, {FIELD: fact}),
    )
    low = {"snapshot_id": item["snapshot_id"], "scenarios": ["low"]}
    args = {
        "action": "create",
        "kind": "stock_price",
        "lines": [dict(low, rate=0.09), dict(low, scenarios=["base"], rate=0.07)],
    }
    for change in (
        {"rate": 0.07},
        {"hurdle": 0.07},
        {"rate": 0.07, "scenarios": ["low", "base"]},
    ):
        bad = api.preview("alice", "chat", "bad", dict(args, lines=[{**low, **change}]))
        assert bad["state"] == "needs_clarification"
        assert "confirmation_token" not in bad["data"]
    for text in ("悲观和基准 7%", "悲观7％", "low 7%", "仅基准 7%"):
        bad = api.preview("alice", "chat", "bad", args, original_text=text)
        assert bad["state"] == "needs_clarification"
    refused = api.preview("alice", "chat", "bad", args, original_text="坚持两档都用 7%")
    assert refused["state"] == "unsupported"
    assert "需要其他模型" in refused["error"]["message"]
    with store._connection() as db:
        assert db.execute("SELECT count(*) FROM valuation_proposals").fetchone()[0] == 0
    reply = api.preview("alice", "chat", "p", args, original_text="悲观9%和基准7%")
    assert reply["state"] == "requires_confirmation", reply
    assert reference.NOTICE in reply["warnings"][0]
    rules = reply["data"]["rules"]
    for rule, key in zip(rules, ["low", "base"]):
        row = item["scenarios"][key]
        assert rule["condition"] == {
            "field": FIELD,
            "op": "lte",
            "scenario": key,
            "currency": "USD",
            "rate": row["rate"],
            "value": row["price"],
        }
        assert rule["snapshot_ref"]["quality"] == item["quality"]
        assert rule["snapshot_ref"]["path"] == f"scenarios.{key}.price"
        assert (
            rule["policy"] == "once"
            and rule["valid_days"] == 90
            and rule["report"] == "brief"
        )
        assert "参考估值" in _rule(rule) and "要求年回报率" not in _rule(rule)
    token = reply["data"]["confirmation_token"]
    assert api.activate("alice", "chat", "p", token)
    confirmed = api.confirm(
        "alice", "chat", "c", {"confirmation_token": token}, "确认估值规则 " + token
    )
    assert confirmed["state"] == "committed", confirmed
    assert reference.NOTICE in confirmed["warnings"][0]
    assert len(store.actions("alice")) == 2
    with store._connection() as db:
        hits = [
            json.loads(r[0])["valuation_hit"]
            for r in db.execute("SELECT context FROM trigger_occurrences")
        ]
    config = {"_trigger_context": {"valuation_hits": hits}}
    summary = valuation_summary(config)
    assert reference.NOTICE in summary.splitlines()[0]
    assert "悲观 · 参考折现率 9%" in summary and "基准 · 参考折现率 7%" in summary
    assert "要求年回报率" not in summary
    assert item["quality"]["reject_if"][0] in valuation_html(config)


def test_reference_rejects_other_class_quote_and_forged_fixed_shares(package, now):
    raw = json.loads((package / "bundle.json").read_bytes())
    env = json.loads((package / "envelope.json").read_bytes())
    text = (package / "report.md").read_text(encoding="utf8")
    inputs = raw["inputs"]
    inputs["us_close"] = {"code": "usBRK.A.N"}
    with pytest.raises(Rejected, match="identity_mismatch"):
        reference.verify(env, raw, text, now)
    del inputs["us_close"]
    cover = inputs["cover"]
    cover.update(status="fixed_reference", current_shares=None, fixed_observation=1)
    with pytest.raises(Rejected, match="invalid_package"):
        reference.verify(env, raw, text, now)
