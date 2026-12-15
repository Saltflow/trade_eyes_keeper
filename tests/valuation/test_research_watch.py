"""Exercise private subscriptions without using an external source or sending."""

import hashlib
import json
import time
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.interactive.feishu_handler import handle_feishu_message
from src.interactive.ingress import DurableIngress
from src.valuation.filings import report_kind
from src.valuation.reports import scope_for
from src.valuation.research_watch import DAILY_CAP, INTERVAL, ResearchWatch


@pytest.mark.parametrize(
    "title,expected",
    [
        ("中国平安：2026年第三季度报告", "季报"),
        ("2026年年度报告摘要", ""),
        ("关于年度报告的董事会决议", ""),
        ("2026年半年度报告", "半年报"),
        ("2026年年度报告", "年报"),
        ("二零二六年中期報告", "半年报"),
        ("ANNUAL REPORT 2026", "年报"),
        ("NOTICE OF ANNUAL REPORT 2026", ""),
        ("Annual report 2026 summary", ""),
    ],
)
def test_titles(title, expected):
    assert report_kind({"title": title}, "hkex") == expected


def test_rejected_quote_explains_cutoff_without_leaking_error():
    from src.valuation.research_watch import _summary

    event = {"symbol": "601318.SS", "day": "2026-10-29", "kind": "季报"}
    item = {"error": {"code": "stale_source", "message": "provider secret"}}
    body = _summary(event, {"state": "failed", "data": {"items": [item]}})
    assert "收盘" in body and "未引用旧估值" in body and "secret" not in body


def test_sec():
    assert report_kind({"type": "10-Q"}, "sec") == "季报"
    assert not report_kind({"type": "8-K", "title": "Annual report"}, "sec")


@pytest.fixture
def service(jobs, now):
    cfg = {"stocks": ["601318"]}
    source = Mock()
    source.items = []
    source.available = True

    def fetch(codes, start, end, **kwargs):
        return {
            codes[0]: {
                "available": source.available,
                "source": "cninfo",
                "coverage_start": start,
                "coverage_end": end,
                "items": source.items,
            }
        }

    source.fetch_announcements_status.side_effect = fetch
    send = Mock(return_value={"outcome": "sent", "platform_message_id": "m"})
    clock = [now]
    service = ResearchWatch(
        jobs.runtime,
        jobs,
        lambda: cfg,
        lambda c: c == "chat",
        send,
        lambda: source,
        lambda: clock[0],
    )
    service.start()
    service.arm = Mock()
    ctx = SimpleNamespace(cancel_event=Event(), mark_side_effect=lambda _: True)

    def step(seconds=0):
        clock[0] += timedelta(seconds=seconds)
        service._poll({}, ctx)

    return SimpleNamespace(
        watch=service,
        step=step,
        source=source,
        send=send,
        clock=clock,
        cfg=cfg,
        ctx=ctx,
    )


def enroll(s):
    proposal = s.watch.propose("chat", "alice", "601318")
    token = proposal.split()[-1]
    assert "无效" in s.watch.confirm(
        "chat", "bob", "601318", hashlib.sha256(token.encode()).hexdigest()
    )
    assert "已订阅" in s.watch.confirm(
        "chat", "alice", "601318", hashlib.sha256(token.encode()).hexdigest()
    )
    assert "无效" in s.watch.confirm(
        "chat", "alice", "601318", hashlib.sha256(token.encode()).hexdigest()
    )
    return token


def report(s, kind="年度"):
    return {
        "title": f"2026年{kind}报告",
        "date": s.clock[0].date().isoformat(),
        "stock_code": "601318",
    }


def test_silent_before_subscription_and_baseline(service):
    s = service
    s.step()
    s.source.fetch_announcements_status.assert_not_called()
    with pytest.raises(ValueError):
        s.watch.propose("chat", "alice", "601628")
    with pytest.raises(ValueError):
        s.watch.propose("group", "alice", "601318")
    s.watch.propose("chat", "alice", "601318")
    s.step()
    s.source.fetch_announcements_status.assert_not_called()
    enroll(s)
    assert "没有生效" in s.watch.describe("chat", "bob")
    s.source.available = False
    s.step()
    assert "不完整" in s.watch.describe("chat", "alice")
    s.source.available = True
    s.source.items = [report(s)]
    s.step(INTERVAL)
    assert "基线" in s.watch.describe("chat", "alice")
    s.step(3 * INTERVAL)
    assert s.source.fetch_announcements_status.call_count == 3
    s.send.assert_not_called()


def test_filing_triggers_real_fresh_job_without_replaying(service, jobs):
    s = service
    scope = scope_for("chat", "alice")
    prior = jobs.query(scope, "r", {"op": "get", "symbols": ["601318"]}, "prev")
    old = prior["data"]["items"][0]["snapshot_id"]
    enroll(s)
    s.step()
    s.source.items = [report(s), report(s)]
    s.step(INTERVAL)
    with jobs.store.connection() as db:
        row = db.execute(
            "select id,payload from execution_runs where source='filing'"
        ).fetchone()
    assert row and json.loads(row["payload"])["filing"]
    jobs.runtime.wait(row["id"], timeout=20)
    s.step()
    s.step(INTERVAL)
    assert s.send.call_count == 1
    assert s.send.call_args.args[0] == "chat"
    assert "601318.SS" in s.send.call_args.args[1]
    assert "尚未纳入" in s.send.call_args.args[1]
    with jobs.store.connection() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM valuation_snapshots WHERE id!=?", (old,)
            ).fetchone()[0]
            == 1
        )
        assert db.execute("SELECT count(*) FROM valuation_reports").fetchone()[0] == 0


def test_stop_before_dispatch_and_expired_consent(service):
    s = service
    token = s.watch.propose("chat", "alice", "601318").split()[-1]
    s.step(901)
    assert "无效" in s.watch.confirm(
        "chat", "alice", "601318", hashlib.sha256(token.encode()).hexdigest()
    )
    enroll(s)
    s.step()
    s.source.items = [report(s)]
    s.step(INTERVAL)
    s.watch.remove("chat", "alice", "601318")
    s.step(INTERVAL)
    assert not s.watch.health()["subscriptions"]
    s.send.assert_not_called()


def test_unknown_delivery_is_never_replayed(service, jobs):
    s = service
    enroll(s)
    s.step()
    s.source.items = [report(s)]
    s.step(INTERVAL)
    with jobs.store.connection() as db:
        run = db.execute(
            "select id from execution_runs where source='filing'"
        ).fetchone()[0]
    jobs.runtime.wait(run, timeout=20)
    s.send.side_effect = TimeoutError
    s.step()
    s.watch.lifecycle(False)
    s.watch.lifecycle(True)
    s.step(INTERVAL)
    assert s.send.call_count == 1
    assert "待核对" in s.watch.describe("chat", "alice")


def test_budget_and_revocation(service, jobs):
    s = service
    enroll(s)
    s.step()
    with jobs.store.connection() as db:
        for i in range(DAILY_CAP):
            db.execute(
                "INSERT INTO filing_events VALUES (?,?,?,?,?,?,?,?,NULL,NULL)",
                (
                    scope_for("chat", "alice"),
                    "601318.SS",
                    "old",
                    str(i),
                    "day",
                    "年度",
                    s.clock[0].timestamp(),
                    "sent",
                ),
            )
    s.source.items = [report(s)]
    s.step(INTERVAL)
    assert "超过" in s.watch.describe("chat", "alice")
    s.cfg["stocks"].clear()
    s.step(INTERVAL)
    assert "变化" in s.watch.describe("chat", "alice")
    assert s.source.fetch_announcements_status.call_count == 2
    s.send.assert_not_called()


def test_wildcard_requires_explicit_research_grant(tmp_path):
    from src.valuation.research_watch import route_authorized

    app = Mock(enabled=True, allowed_chat_ids={"*"})
    app.execution_runtime.store.path = tmp_path / "db"
    app.gate.is_allowed.return_value = True
    assert not route_authorized(app, "chat")
    (tmp_path / "filing_watch_chats.sha256").write_text(
        hashlib.sha256(b"chat").hexdigest()
    )
    assert route_authorized(app, "chat")
    assert not route_authorized(app, "other")
    app.gate.is_allowed.return_value = False
    assert not route_authorized(app, "chat")


def test_real_timer_dispatch(jobs):
    factory = Mock()
    done = Event()

    def fetch(codes, start, end, **kwargs):
        done.set()
        return {
            codes[0]: {
                "available": True,
                "source": "cninfo",
                "coverage_start": start,
                "coverage_end": end,
                "items": [],
            }
        }

    factory.return_value.fetch_announcements_status.side_effect = fetch
    watch = ResearchWatch(
        jobs.runtime,
        jobs,
        lambda: {"stocks": ["601318"]},
        lambda c: c == "chat",
        Mock(),
        factory,
    )
    watch.start()
    try:
        enroll(SimpleNamespace(watch=watch))
        assert done.wait(12)
        for _ in range(100):
            if "基线" in watch.describe("chat", "alice"):
                break
            time.sleep(0.02)
        assert "基线" in watch.describe("chat", "alice")
        watch.send.assert_not_called()
        assert factory.call_count == 1
    finally:
        watch.lifecycle(False)


def test_revocation_cancels_pending_work(service, jobs):
    s = service
    enroll(s)
    s.step()
    s.source.items = [report(s)]
    s.step(INTERVAL)
    s.cfg["stocks"].clear()
    s.step()
    with jobs.store.connection() as db:
        assert db.execute("SELECT cancelled FROM valuation_jobs").fetchone()[0] == 1
        assert db.execute("SELECT state FROM filing_events").fetchone()[0] == "stopped"
    s.send.assert_not_called()


def test_authenticated_private_route(service, jobs):
    app = Mock(
        enabled=True,
        assistant_enabled=True,
        execution_runtime=jobs.runtime,
        research_watch=service.watch,
    )
    app.gate.is_allowed.return_value = True
    app.access.accept.return_value = "accepted"
    m = {
        "message_id": "m",
        "chat_id": "chat",
        "chat_type": "group",
        "message_type": "text",
        "content": json.dumps({"text": "/tek 订阅 601318"}),
    }
    event = {
        "message": m,
        "sender": {"sender_id": {"open_id": "alice"}, "sender_type": "user"},
    }
    body = {"header": {"event_type": "im.message.receive_v1"}, "event": event}
    assert handle_feishu_message(app, body) == "ignored"
    app.send_message.assert_not_called()
    m["chat_type"] = "p2p"
    assert handle_feishu_message(app, body) == "accepted"
    assert "/tek 确认订阅" in app.send_message.call_args.args[1]
    app.command_executor.execute.assert_not_called()
    assert not service.watch.health()["subscriptions"]
    confirmation = app.send_message.call_args.args[1].splitlines()[-1]
    m.update(message_id="consent", content=json.dumps({"text": confirmation}))
    inbox = DurableIngress(jobs.store.path, "app", ["chat"])
    inbox.accept(body)
    assert confirmation.split()[-1] not in inbox.pending()[0]["payload"]
    inbox.dispatch(app, handle_feishu_message)
    assert service.watch.health()["subscriptions"] == 1
    inbox.accept(body)
    inbox.dispatch(app, handle_feishu_message)
    assert app.send_message.call_count == 2


@pytest.mark.parametrize(
    "item,source,expected",
    [
        ({"title": "关于重大资产重组的公告"}, "cninfo", "重大资产重组"),
        ({"title": "非常重大收購事項"}, "hkex", "重大收购或出售"),
        ({"title": "PROFIT WARNING"}, "hkex", "业绩预告或预警"),
        ({"type": "8-K"}, "sec", "重大事项（8-K）"),
        ({"type": "10-Q"}, "sec", ""),
        ({"title": "2026年年度报告"}, "cninfo", ""),
        ({"title": "股东会通知"}, "cninfo", ""),
    ],
)
def test_explicit_major_classification(item, source, expected):
    from src.valuation.watch_topics import disclosure_kind

    assert disclosure_kind(item, source, {"重大公告"}) == expected
    if expected:
        assert not disclosure_kind(item, source, {"财报"})


def subscribe_topics(s, topics):
    from src.interactive.tek_commands import reply

    app = Mock(
        assistant_enabled=True,
        execution_runtime=s.watch.execution,
        research_watch=s.watch,
    )
    app.gate.is_allowed.return_value = True
    proposal = reply(app, "chat", "alice", f"/tek 订阅 601318 {topics}")
    assert topics in proposal
    assert "已订阅" in reply(app, "chat", "alice", proposal.splitlines()[-1])


def test_legacy_grant_and_unconfirmed_replacement_never_expand_scope(service, jobs):
    s = service
    enroll(s)
    s.step()
    strict = s.watch.propose("chat", "alice", "601318", "重大公告")
    s.source.items = [dict(report(s), title="关于重大合同的公告")]
    s.step(INTERVAL)
    assert "重大公告" not in s.watch.describe("chat", "alice")
    with jobs.store.connection() as db:
        assert db.execute("SELECT count(*) FROM valuation_jobs").fetchone()[0] == 0
    with pytest.raises(ValueError, match="invalid_topics"):
        s.watch.propose("chat", "alice", "601318", "全部")
    subscribe_topics(s, "重大公告")
    assert "无效" in s.watch.confirm(
        "chat",
        "alice",
        "601318",
        hashlib.sha256(strict.split()[-1].encode()).hexdigest(),
    )
    s.step()
    s.source.items.extend(
        [
            report(s),
            dict(report(s), title="重大诉讼公告"),
            dict(report(s), title="重大诉讼公告"),
        ]
    )
    s.step(INTERVAL)
    with jobs.store.connection() as db:
        runs = db.execute(
            "select id from execution_runs where source='filing'"
        ).fetchall()
    assert len(runs) == 1
    jobs.runtime.wait(runs[0][0], timeout=20)
    s.step()
    s.step(INTERVAL)
    assert s.send.call_count == 1
    assert "重大诉讼" in s.send.call_args.args[1]


def test_effective_valuation_comparison_uses_admitted_package_only(service, jobs):
    from src.valuation.watch_topics import latest_point

    scope = scope_for("chat", "alice")
    response = jobs.query(scope, "v", {"op": "get", "symbols": ["601318"]}, "v")
    item = response["data"]["items"][0]
    point = latest_point(jobs, scope, "601318.SS", service.clock[0])
    assert point and point["id"] == item["snapshot_id"] and not point["filing"]
    assert point["prices"] == item["scenarios"]["base"]["hurdle_prices_quote"]
    assert not latest_point(
        jobs, scope_for("chat", "bob"), "601318.SS", service.clock[0]
    )
    assert not latest_point(
        jobs, scope, "601318.SS", service.clock[0] + timedelta(days=1)
    )


def test_value_change_private_summary_no_export_loop_and_revocation(
    service, jobs, monkeypatch
):
    s = service
    subscribe_topics(s, "估值变化")
    current = [None]

    def point(_jobs, scope, symbol, at):
        assert scope == scope_for("chat", "alice") and symbol == "601318.SS"
        return current[0]

    monkeypatch.setattr("src.valuation.research_watch.latest_point", point)

    def publish(snapshot, amount, filing=False):
        current[0] = {
            "id": snapshot,
            "date": "2026-12-11",
            "at": s.clock[0].isoformat(),
            "prices": {"0.07": amount},
            "currency": "CNY",
            "basis": "dividend_pv",
            "filing": filing,
        }
        s.step(INTERVAL)

    s.step()
    assert "等待有效" in s.watch.describe("chat", "alice")
    publish("first", 90)
    publish("same", 90)
    publish("own", 100, True)
    s.send.assert_not_called()
    publish("changed", 110)
    s.step(INTERVAL)
    assert s.send.call_count == 1
    assert "100 → 110" in s.send.call_args.args[1]
    s.ctx.mark_side_effect = lambda _: False
    publish("pending", 120)
    s.watch.remove("chat", "alice", "601318")
    s.ctx.mark_side_effect = lambda _: True
    s.step(INTERVAL)
    assert s.send.call_count == 1
    s.source.fetch_announcements_status.assert_not_called()
    with jobs.store.connection() as db:
        assert db.execute("SELECT count(*) FROM valuation_jobs").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM filing_changes").fetchone()[0] == 0
        assert (
            db.execute(
                "SELECT receipt FROM filing_events WHERE state='sent'"
            ).fetchone()[0]
            == "m"
        )
        assert (
            db.execute(
                "SELECT count(*) FROM filing_events WHERE state='stopped'"
            ).fetchone()[0]
            == 1
        )


def test_pre_upgrade_rows_and_consents_only_authorize_reports(jobs, now):
    with jobs.store.connection() as db:
        db.executescript("""
            CREATE TABLE filing_watch (
                scope TEXT, symbol TEXT, chat TEXT NOT NULL, generation TEXT UNIQUE,
                started REAL NOT NULL, next_at REAL NOT NULL, checked REAL,
                state TEXT NOT NULL, PRIMARY KEY(scope,symbol));
            CREATE TABLE filing_consent (
                scope TEXT PRIMARY KEY,symbol TEXT,digest TEXT,expires REAL);
        """)
        db.execute(
            "INSERT INTO filing_watch VALUES ('scope','601318.SS','chat','generation',?,?,NULL,'new')",
            (now.timestamp(), now.timestamp()),
        )
        db.execute(
            "INSERT INTO filing_consent VALUES (?,?,?,?)",
            (scope_for("chat", "alice"), "601318.SS", "proof", now.timestamp() + 900),
        )
    watch = ResearchWatch(
        jobs.runtime,
        jobs,
        lambda: {"stocks": ["601318"]},
        lambda _: True,
        Mock(),
        clock=lambda: now,
    )
    watch.arm = Mock()
    watch.start()
    assert "财报" in watch.confirm("chat", "alice", "601318", "proof")
    with jobs.store.connection() as db:
        rows = db.execute("SELECT topics FROM filing_watch").fetchall()
        assert [r[0] for r in rows] == ["财报", "财报"]
