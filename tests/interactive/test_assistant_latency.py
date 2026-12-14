"""Offline Feishu latency, owner filtering, and crash-boundary regression tests."""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec

import pytest

from src.interactive.assistant.latency import TurnLatency, read_latency_summary
from src.interactive.assistant.service import FeishuAssistant
from src.interactive.assistant.store import ProposalStore, TurnEvents
from src.interactive.ingress import DurableIngress


@pytest.fixture
def clock(monkeypatch):
    ticks = [0.0]
    monkeypatch.setattr(
        "src.interactive.assistant.latency.time",
        SimpleNamespace(time=lambda: 100.0, monotonic=lambda: ticks[0]),
    )
    return ticks


@pytest.fixture
def assistant(tmp_path, real_pi_bridge):
    service = FeishuAssistant(
        {},
        Mock(return_value=(True, "ok")),
        project_root=tmp_path,
        configuration=Mock(),
        client=Mock(),
        start_workers=False,
    )
    try:
        yield service
    finally:
        service.stop()


def test_real_pi_timing_and_batched_events(assistant, clock):
    store = assistant.store
    ingress = DurableIngress(store.path, "app", ["chat"])
    ingress.accept(
        {
            "header": {"event_type": "im.message.receive_v1"},
            "event": {"message": {"chat_id": "chat", "message_id": "message"}},
        }
    )
    turn = store.begin_turn("chat", "owner", "message", "private question")
    trace = []
    with store.connection() as db:
        db.execute("UPDATE execution_ingress SET created=92")
        db.execute("UPDATE conversation_turns SET created=95")
        db.set_trace_callback(trace.append)

    def complete(messages, tools, *, deadline):
        assert deadline > 0
        clock[0] += 0.1
        if assistant.client.complete.call_count == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call",
                        "type": "function",
                        "function": {"name": "read_configuration", "arguments": "{}"},
                    }
                ],
            }
        return {"role": "assistant", "content": "private answer"}

    def tool(*args):
        clock[0] += 0.2
        return {"ok": True}

    def send(*args):
        clock[0] += 0.3
        # A second reader can see the intent before the send returns.
        with closing(sqlite3.connect(store.path)) as reader:
            state, body = reader.execute(
                "SELECT state,body FROM conversation_deliveries"
            ).fetchone()
            assert (state, body) == ("submitted", "private answer")
        return True, "private receipt"

    # Preserve the keyword-only deadline signature inspected by the harness.
    assistant.client.complete = create_autospec(complete, side_effect=complete)
    assistant._call_tool = tool
    assistant.send_message.side_effect = send
    assistant.handle("chat", "owner", "private question", "message", turn, app_id="app")
    summary = read_latency_summary(store.path, now=store.turn(turn)["updated"])
    assert summary["slowest"] == [
        {
            "turn_id": turn,
            "status": "completed",
            "receive_ms": 3000,
            "queue_ms": 5000,
            "model_ms": 200,
            "tool_ms": 200,
            "delivery_ms": 300,
            "model_calls": 2,
            "tool_calls": 1,
            "delivery_calls": 1,
            "total_ms": 8700,
        }
    ]
    assert "private" not in json.dumps(summary)
    row = store.recent_turns("chat", "owner")[0]
    assert [item["kind"] for item in row["events"]][-2:] == ["reply", "delivery"]
    # Only one running write and one final update regardless of event count.
    updates = [s for s in trace if s.startswith("UPDATE conversation_turns SET")]
    assert len(updates) == 2
    assert len(row["events"]) > trace.count("COMMIT") > 0


def test_failures_are_counted_and_keep_durable_unknown_receipt(assistant, clock):
    def fail(*args, **kwargs):
        clock[0] += 0.125
        raise TimeoutError("sensitive detail")

    assistant.client.complete.side_effect = fail
    assistant.send_message.side_effect = fail
    assistant.handle("chat", "owner", "question")
    store = ProposalStore(assistant.store.path)
    turn = store.recent_turns("chat", "owner")[0]
    summary = read_latency_summary(store.path, now=turn["updated"])
    row = summary["slowest"][0]
    assert row["status"] == "delivery_failed"
    assert row["model_ms"] == row["delivery_ms"] == 125
    assert row["model_calls"] == row["delivery_calls"] == 1
    assert row["tool_calls"] == 0
    assert "sensitive" not in json.dumps(summary)
    assert store.prepare_reply(row["turn_id"], "0", "chat", turn["answer"])[1:] == (
        False,
        "unknown",
    )


def test_nested_preview_and_error_are_not_double_counted(clock):
    timing = TurnLatency()
    with pytest.raises(ValueError), timing.measure("tool"):
        clock[0] += 0.3
        with timing.measure("delivery"):
            clock[0] += 0.2
        raise ValueError
    assert timing.snapshot()["tool_ms"] == 300
    assert timing.snapshot()["delivery_ms"] == 200
    assert timing.snapshot()["total_ms"] == 500


def test_owner_window_percentile_retention_and_read_only(tmp_path, monkeypatch):
    path = tmp_path / "missing #.sqlite3"
    assert not read_latency_summary(path)["available"]
    assert not path.exists()
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE legacy (id TEXT)")
    assert not read_latency_summary(path)["available"]
    store = ProposalStore(path)
    assert read_latency_summary(path)["available"]
    assert read_latency_summary(path)["p95_ms"] is None
    now = 123_456_789.0
    monkeypatch.setattr("src.interactive.assistant.store.time.time", lambda: now)

    def finish(chat, sender, total_ms):
        turn = store.begin_turn(chat, sender, "", "private")
        values = dict(TurnLatency().snapshot(), total_ms=total_ms)
        store.finish_turn(turn, "completed", latency=values)
        return turn

    finish("a", "owner", 6000)
    now += 3601
    for n in range(1, 21):
        finish("a", "owner", n)
    finish("b", "owner", 4000)
    finish("a", "other", 5000)
    global_summary = read_latency_summary(path, limit=1, window_hours=1)
    assert global_summary["count"] == 22
    assert global_summary["slowest"][0]["total_ms"] == 5000
    summary = read_latency_summary(
        path, chat="a", sender="owner", limit=1, window_hours=1
    )
    assert summary["count"] == 20
    assert summary["p50_ms"] == 10 and summary["p95_ms"] == 19
    assert [row["total_ms"] for row in summary["slowest"]] == [20]
    assert read_latency_summary(path, chat="b", sender="other")["count"] == 0
    now += 31 * 86400
    assert store.prune_conversations() == 23
    with store.connection() as db:
        assert (
            db.execute("SELECT COUNT(*) FROM conversation_latency").fetchone()[0] == 0
        )


@pytest.mark.parametrize(
    "options",
    [
        {"chat": "a"},
        {"sender": "s"},
        {"chat": "a", "sender": " "},
        {"window_hours": False},
        {"limit": -1},
        {"now": float("nan")},
    ],
)
def test_invalid_queries_fail_closed(tmp_path, options):
    with pytest.raises(ValueError):
        read_latency_summary(tmp_path / "assistant.db", **options)


def test_failed_commit_preserves_buffer_and_previous_delivery_intent(tmp_path):
    store = ProposalStore(tmp_path / "assistant.db")
    turn = store.begin_turn("chat", "owner", "", "question")
    events = TurnEvents(turn)
    for _ in range(2):
        events.append("tool_error", {"error": "failed"})
    identity, _, _ = store.prepare_reply(turn, "0", "chat", "reply", events=events)
    assert not events.pending
    events.append("delivery", {"ok": True})
    with store.connection() as db:
        db.execute(
            "CREATE TRIGGER deny BEFORE INSERT ON conversation_events "
            "BEGIN SELECT RAISE(ABORT,'unavailable'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        store.finish_reply(identity, "sent", {}, events=events)
    assert len(events.pending) == 1
    assert store.prepare_reply(turn, "0", "chat", "reply")[1:] == (False, "submitted")
    with store.connection() as db:
        db.execute("DROP TRIGGER deny")
    store.finish_reply(identity, "sent", {}, events=events)
    assert [e["kind"] for e in store.recent_turns("chat", "owner")[0]["events"]] == [
        "tool_error",
        "delivery",
    ]


def test_split_reply_and_legacy_prepared_row_remain_idempotent(tmp_path):
    store = ProposalStore(tmp_path / "assistant.db")
    turn = store.begin_turn("chat", "owner", "", "question")
    identity, changed, _ = store.prepare_reply(turn, "0", "chat", "part one")
    assert changed
    with store.connection() as db:
        db.execute("UPDATE conversation_deliveries SET state='prepared'")
    assert store.prepare_reply(turn, "0", "chat", "part one") == (
        identity,
        True,
        "prepared",
    )
    store.finish_reply(identity, "sent", {"ok": True})
    assert store.prepare_reply(turn, "0", "chat", "part one")[1:] == (False, "sent")
    with pytest.raises(ValueError, match="cannot be rebound"):
        store.prepare_reply(turn, "0", "another-chat", "part one")
    assert store.prepare_reply(turn, "1", "chat", "part two")[1]
