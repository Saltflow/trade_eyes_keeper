"""Reconcile actual trigger tables in a temporary executor database."""

import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.core.execution import ExecutionStore
from src.interactive.tek_commands import reply
from src.triggers import TriggerStore
from src.triggers.self_check import describe_signals, evaluation_counts, inspect_signals


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "signals.sqlite3"
    ExecutionStore(path)
    store = TriggerStore(path)
    with store.transaction() as db:
        for number, diagnostic in enumerate(
            [
                {
                    "truth": "unknown",
                    "reasons": ["quotes.601318.last:stale"],
                    "collection_slot": "2026-12-14T01:50:00Z",
                },
                {"status": "waiting_for_data"},
                {"truth": "false"},
                {"truth": "true"},
                {"truth": "unknown"},
                {},
                {"truth": "true"},
                {"truth": "true"},
            ],
            1,
        ):
            owner = "other" if number == 8 else "alice"
            db.execute(
                """INSERT INTO trigger_definitions VALUES (?,?,'secret','{}','active',2,?,'','')""",
                (owner, number, str(number)),
            )
            db.execute(
                """INSERT INTO trigger_state(owner,number,last_truth,diagnostic)
                VALUES (?,?,'true',?)""",
                (owner, number, json.dumps(diagnostic)),
            )
        db.execute(
            """INSERT INTO valuation_lines VALUES('alice',7,'different','x',1,'{}','blocked')"""
        )
        for key, revision, state, data in [
            ("old", 1, "failed", {}),
            ("first", 2, "failed", {}),
            (
                "current",
                2,
                "uncertain",
                {
                    "status": "partial",
                    "deliveries": {
                        "feishu": {"status": "sent"},
                        "email": {
                            "status": "failed",
                            "detail": "secret",
                            "pdf": {"status": "failed"},
                        },
                        "telegram": {"status": "not_requested"},
                    },
                },
            ),
            ("old2", 1, "failed", {}),
        ]:
            db.execute(
                """INSERT INTO trigger_actions
                (id,owner,number,occurrence_key,action_index,revision,kind,payload,state,created_at,updated_at,result)
                VALUES (?,'alice',1,?,1,?,'brief','{}',?,'2026-12-14','2026-12-14',?)""",
                (key, key, revision, state, json.dumps(data)),
            )
    return store


def test_signals_snapshot_and_delivery(store):
    result = inspect_signals(store.path, owner="alice", chat="private")
    assert [r["evaluation"] for r in result["rules"]] == [
        "stale",
        "waiting",
        "false",
        "matched",
        "unknown",
        "missing",
    ]
    assert "采集时段 2026-12-14 09:50" in describe_signals(result, 1)
    assert len(result["actions"]) == 1
    assert result["actions"][0]["receipts"] == {"email": "failed", "feishu": "sent"}
    body = describe_signals(result)
    assert "邮件失败" in body and "飞书已确认" in body and "部分完成" in body
    assert "过期行情 601318" in body and "邮件 PDF失败" in body
    assert "secret" not in body and "Telegram" not in body
    assert "未找到" in describe_signals(result, 7)
    assert evaluation_counts(store.path) == {
        "stale": 1,
        "waiting": 1,
        "false": 1,
        "matched": 2,
        "unknown": 1,
        "missing": 1,
        "blocked": 1,
    }


def test_scope_and_private_command(store):
    app = SimpleNamespace(
        assistant_enabled=True,
        gate=Mock(),
        execution_runtime=SimpleNamespace(store=store),
    )
    assert "行情或资料过期" in reply(app, "private", "alice", "/tek 自检 1")
    assert "未找到" in reply(app, "private", "other", "/tek 自检 1")
    app.gate.is_allowed.return_value = False
    with pytest.raises(PermissionError):
        reply(app, "private", "alice", "/tek 自检")


def test_read_only(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        inspect_signals(path, owner="alice", chat="private")
    assert not path.exists()
