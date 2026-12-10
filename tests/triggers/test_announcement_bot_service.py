"""S5b1 offline management; identities are explicitly synthetic local records."""

import hashlib
import json
import smtplib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta, timezone
from threading import Barrier

import pytest
import requests

from src.triggers.announcement_bot_service import (
    AnnouncementPreviewError,
    confirm_preview,
    delete_rule,
    list_rules,
    pause_rule,
    preview_rule,
    resume_rule,
)
from src.triggers.announcement_dependencies import plan_announcement_dependencies
from src.triggers.announcement_store import AnnouncementStore
from tests.triggers.test_announcement_admission import SLOT
from tests.triggers.test_announcement_store import create, persist

RECORDS = {
    "000958": {
        "market": "A",
        "security_type": "company",
        "exchange": "SZSE",
        "name": "Synthetic A identity",
    },
    "00700.HK": {
        "market": "HK",
        "security_type": "company",
        "exchange": "HKEX",
        "name": "Synthetic HK identity",
    },
    "AAPL": {
        "market": "US",
        "security_type": "company",
        "exchange": "NASDAQ",
    },
}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("S5b1 must not fetch, submit reports or send")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(smtplib, "SMTP", forbidden)
    monkeypatch.setattr(smtplib, "SMTP_SSL", forbidden)
    from src.core import report_execution
    from src.data.announcement_fetcher import AnnouncementFetcher

    monkeypatch.setattr(AnnouncementFetcher, "__init__", forbidden)
    monkeypatch.setattr(report_execution, "submit_report", forbidden)


@pytest.fixture
def store(tmp_path):
    return AnnouncementStore(tmp_path / "management.sqlite")


def preview(store, **kwargs):
    args = {
        "owner": "owner",
        "chat": "chat",
        "label": "资产注入观察",
        "topics": ("asset_injection",),
        "symbols": ("000958",),
        "identity_records": RECORDS,
        "now": SLOT,
        **kwargs,
    }
    return preview_rule(store, **args)


def confirm(store, view, **kwargs):
    return confirm_preview(
        store,
        kwargs.pop("owner", "owner"),
        kwargs.pop("chat", "chat"),
        token=kwargs.pop("token", view["preview_token"]),
        now=kwargs.pop("now", SLOT + timedelta(seconds=1)),
        **kwargs,
    )


def test_000958_preview_confirm_reopen_and_idempotent_receipt(store):
    view = preview(store)
    assert not store.list_active_rules()
    assert view["confirmation_required"]
    assert view["identity_scope"]["identity_status"] == "inferred"
    identity = view["identity_scope"]["identities"][0]
    assert (identity["market"], identity["source"], identity["name"]) == (
        "A",
        "cninfo",
        "Synthetic A identity",
    )
    assert identity["evidence_hash"] and identity["evidence_version"]
    alias = next(t for t in view["expanded_terms"] if t["alias_id"])
    assert alias["phrase"] == "发行股份购买资产"
    assert alias["alias_hash"]
    assert view["slots"]["weekdays"] == ["09:50", "11:00", "13:30", "14:30", "19:00"]
    assert view["slots"]["weekends_A_only"] == ["10:00", "14:00", "19:00"]
    assert view["policy"]["series_cooldown_seconds"] == 604800
    assert any("B解禁" in s for s in view["coverage_gaps"])
    assert (
        view["expires_at"]
        == (SLOT + timedelta(minutes=10)).astimezone(timezone.utc).isoformat()
    )
    with sqlite3.connect(store.path) as db:
        raw, digest = db.execute(
            "SELECT preview_json,token_digest FROM announcement_previews"
        ).fetchone()
    assert view["preview_token"] not in raw
    assert digest == hashlib.sha256(view["preview_token"].encode()).hexdigest()
    receipt = confirm(store, view, expected_preview_hash=view["preview_hash"])
    assert receipt["number"] == 1 and receipt["status"] == "created"
    rule = store.load_rule("owner", 1)
    assert rule.identity_scope.identity_status == "confirmed"
    assert rule.identity_scope.confirmed_by == "owner"
    assert rule.identity_scope.rule_hash == rule.spec.sha256
    assert confirm(AnnouncementStore(store.path), view) == receipt
    assert len(store.list_active_rules()) == 1
    assert preview(store)["action_routes"] == view["action_routes"]
    assert preview(store, chat="another")["action_routes"] != view["action_routes"]


@pytest.mark.parametrize(
    "case", ["owner", "chat", "token", "hash", "expired", "before"]
)
def test_invalid_confirmation_never_creates_rule(store, case):
    view = preview(store)
    args = {
        "owner": {"owner": "other"},
        "chat": {"chat": "other"},
        "token": {"token": view["preview_token"] + "x"},
        "hash": {"expected_preview_hash": "bad"},
        "expired": {"now": SLOT + timedelta(minutes=10)},
        "before": {"now": SLOT - timedelta(microseconds=1)},
    }[case]
    with pytest.raises(AnnouncementPreviewError):
        confirm(store, view, **args)
    assert not store.list_active_rules()


def test_stored_preview_tampering_rejected(store):
    view = preview(store)
    with sqlite3.connect(store.path) as db:
        raw = json.loads(
            db.execute("SELECT preview_json FROM announcement_previews").fetchone()[0]
        )
        raw["spec"]["label"] = "tampered"
        db.execute(
            "UPDATE announcement_previews SET preview_json=?", (json.dumps(raw),)
        )
    with pytest.raises(AnnouncementPreviewError, match="preview_hash_mismatch"):
        confirm(store, view)
    assert not store.list_active_rules()


@pytest.mark.parametrize(
    "args",
    [
        {"topics": (), "keywords": ()},
        {"symbols": ()},
        {"symbols": None},
        {"symbols": ("not/a/symbol",)},
        {"identity_records": {"000958": {"market": "A", "exchange": "NASDAQ"}}},
        {"actions": ("optimize",)},
        {"ttl_seconds": 0},
        {"route_keys": {}},
        {"synonyms_version": ""},
        {"config": []},
        {"topics": "asset_injection"},
        {"actions": ({"kind": "daily", "payload": {"chat_id": "spoofed"}},)},
    ],
)
def test_invalid_preview_does_not_create(store, args):
    with pytest.raises(ValueError):
        preview(store, **args)
    assert not store.list_active_rules()


def test_literal_keywords_do_not_silently_become_topics_and_us_capability(store):
    view = preview(store, topics=(), keywords=("资产注入",))
    assert view["spec"]["event"]["synonyms_version"] == "literal-only"
    assert not any(t["alias_id"] for t in view["expanded_terms"])
    with pytest.raises(AnnouncementPreviewError, match="keyword_field_unavailable"):
        preview(store, topics=(), keywords=("results",), symbols=("AAPL",))
    us = preview(
        store,
        topics=(),
        keywords=("results",),
        symbols=("AAPL",),
        keyword_fields=("primaryDocDescription",),
    )
    assert us["capabilities"][0]["available"]
    assert "not_form_label" in us["capabilities"][0]["gaps"][0]


@pytest.mark.parametrize("pool", [False, True])
def test_multiple_symbols_and_frozen_pool_scope(store, pool):
    config = {"stocks": ["000958", "00700.HK"]}
    view = preview(
        store, symbols=None if pool else tuple(config["stocks"]), config=config
    )
    assert len(view["identity_scope"]["identities"]) == 2
    assert any(
        "alias_not_applicable" in gap
        for row in view["capabilities"]
        for gap in row["gaps"]
    )
    assert not store.list_active_rules()
    config["stocks"].append("AAPL")
    confirm(store, view)
    scope = store.load_rule("owner", 1).identity_scope
    assert scope.symbols == ("000958", "00700")  # Existing S1 canonical HK code.
    assert "AAPL" not in scope.symbols
    record = store.load_rule("owner", 1)
    plan = plan_announcement_dependencies(
        config, [record.admission_rule.binding], slot_at=SLOT
    )
    assert all(q.canonical_symbol != "AAPL" for q in plan.queries)
    if pool:
        assert any(
            d.symbol == "AAPL" and d.code == "identity_confirmation_required"
            for d in plan.diagnostics
        )


def test_concurrent_same_token_is_single_creation(store):
    view = preview(store)
    barrier = Barrier(2)

    def worker():
        reopened = AnnouncementStore(store.path)
        barrier.wait(timeout=10)
        return confirm(reopened, view)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker) for _ in range(2)]
        receipts = [f.result(timeout=30) for f in futures]
    assert receipts[0] == receipts[1]
    assert len(store.list_active_rules()) == 1
    with sqlite3.connect(store.path) as db:
        assert (
            db.execute("SELECT next_number FROM announcement_rule_numbers").fetchone()[
                0
            ]
            == 2
        )


def test_concurrent_different_tokens_allocate_unique_numbers(store):
    views = [preview(store, label=f"rule {i}") for i in range(2)]
    barrier = Barrier(2)

    def worker(view):
        barrier.wait(timeout=10)
        return confirm(store, view)

    with ThreadPoolExecutor(max_workers=2) as pool:
        receipts = list(pool.map(worker, views))
    assert {r["number"] for r in receipts} == {1, 2}


def test_failed_token_consumption_rolls_back_rule_state_and_number(store):
    view = preview(store)
    with sqlite3.connect(store.path) as db:
        db.execute("""CREATE TRIGGER fail_confirmation BEFORE UPDATE ON announcement_previews
            BEGIN SELECT RAISE(ABORT,'synthetic failure after rule creation'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic failure"):
        confirm(store, view)
    assert not store.list_active_rules()
    assert not store.snapshot()["announcement_states"]
    with sqlite3.connect(store.path) as db:
        assert (
            db.execute("SELECT COUNT(*) FROM announcement_rule_numbers").fetchone()[0]
            == 0
        )
        db.execute("DROP TRIGGER fail_confirmation")
    assert confirm(store, view)["number"] == 1


def test_lifecycle_owner_isolation_number_never_reused_and_receipt_stable(store):
    view = preview(store)
    receipt = confirm(store, view)
    assert pause_rule(store, "owner", 1, now=SLOT)["state"] == "paused"
    assert list_rules(store, "owner", now=SLOT)[0]["next_slot"] is None
    assert resume_rule(store, "owner", 1, now=SLOT)["state"] == "active"
    assert delete_rule(store, "owner", 1, now=SLOT)["state"] == "deleted"
    assert confirm(store, view) == receipt  # Historic receipt, no resurrection.
    assert store.load_rule("owner", 1).state == "deleted"
    assert confirm(store, preview(store))["number"] == 2
    assert confirm(store, preview(store, owner="other"), owner="other")["number"] == 1
    assert [r["number"] for r in list_rules(store, "owner", now=SLOT)] == [1, 2]
    assert len(list_rules(store, "other", now=SLOT)) == 1
    with pytest.raises(KeyError):
        pause_rule(store, "intruder", 1, now=SLOT)
    create(store, number=50, request="existing-explicit")
    assert confirm(store, preview(store))["number"] == 51


@pytest.mark.parametrize(
    "policy,eligibility",
    [("send_accepted", "eligible"), ("discard_accepted", "cancelled")],
)
def test_pending_lifecycle_and_last_batch_coverage(store, policy, eligibility):
    view = preview(store)
    confirm(store, view)
    record = store.load_rule("owner", 1)
    persist(store, record)
    items = list_rules(store, "owner", now=SLOT)
    assert items[0]["last_batch"]["status"] == "immediate"
    assert items[0]["coverages"]
    assert items[0]["last_complete_coverage"] is None
    assert items[0]["next_digest_due"] is None
    pause_rule(store, "owner", 1, now=SLOT)
    with pytest.raises(ValueError):
        resume_rule(store, "owner", 1, now=SLOT)
    resume_rule(store, "owner", 1, now=SLOT, pending_policy=policy)
    reopened = AnnouncementStore(store.path)
    assert reopened.snapshot()["announcement_batches"][0]["eligibility"] == eligibility
    delete_rule(reopened, "owner", 1, now=SLOT)
    assert reopened.snapshot()["announcement_batches"][0]["eligibility"] == "cancelled"


def test_brief_daily_routes_custom_routes_and_next_weekend_slot(store):
    view = preview(store, actions=("daily", "brief"))
    routes = {
        r["action_hash"]: "authenticated:" + r["action_hash"]
        for r in view["action_routes"]
    }
    custom = preview(store, actions=("daily", "brief"), route_keys=routes)
    assert {r["route_key"] for r in custom["action_routes"]} == set(routes.values())
    confirm(store, custom)
    weekend = SLOT + timedelta(days=2)
    row = list_rules(store, "owner", now=weekend)[0]
    assert row["next_collection_slot"].endswith("10:00:00+08:00")
    assert len(store.load_rule("owner", 1).action_routes) == 2


def test_external_transaction_requires_same_database_and_active_transaction(
    store, tmp_path
):
    template = create(store)
    for path in (store.path, tmp_path / "wrong.sqlite"):
        with sqlite3.connect(path) as db:
            if path != store.path:
                db.execute("BEGIN IMMEDIATE")
            with pytest.raises(
                ValueError, match="announcement_store_transaction_required"
            ):
                store.create_rule(
                    "owner",
                    template.spec,
                    template.identity_scope,
                    template.action_routes,
                    "invalid-transaction",
                    db=db,
                )


def test_waiting_list_separates_daily_summary_from_weekend_collection(store):
    confirm(store, preview(store))
    record = store.load_rule("owner", 1)
    persist(store, record, ids=("first",))
    persist(store, record, slot=SLOT.replace(hour=11, minute=0), ids=("later",))
    row = list_rules(store, "owner", now=SLOT + timedelta(days=1, hours=10))[0]
    assert row["last_batch"]["status"] == "waiting"
    assert row["next_digest_due"]
    assert row["next_slot"].endswith("09:50:00+08:00")
    assert row["next_collection_slot"].endswith("10:00:00+08:00")
    assert row["next_summary_slot"] == row["next_slot"]


def test_ttl_boundary_and_confirmed_expired_token_cannot_create_again(store):
    view = preview(store)
    receipt = confirm(store, view, now=SLOT + timedelta(minutes=10, microseconds=-1))
    with pytest.raises(AnnouncementPreviewError, match="preview_expired"):
        confirm(store, view, now=SLOT + timedelta(minutes=10))
    assert store.load_rule("owner", receipt["number"]).state == "active"
    assert len(store.list_active_rules()) == 1


def test_corrupt_preview_json_has_explicit_error_and_no_creation(store):
    view = preview(store)
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE announcement_previews SET preview_json='{' ")
    with pytest.raises(AnnouncementPreviewError, match="preview_payload_invalid"):
        confirm(store, view)
    assert not store.list_active_rules()
