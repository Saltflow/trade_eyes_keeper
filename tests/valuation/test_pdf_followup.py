from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.interactive.assistant.valuation_report_tools import recent_pdf
from src.valuation import Rejected
from src.valuation.reports import _validate_snapshot, scope_for


@pytest.fixture
def owner(jobs, monkeypatch, now):
    monkeypatch.setattr("src.valuation.reports.utcnow", lambda: now)
    monkeypatch.setattr("src.valuation.artifacts.utcnow", lambda: now)
    jobs.reports.allowed = lambda chat: chat == "chat"
    scope = scope_for("chat", "alice")
    result = jobs.query(scope, "r", {"op": "get", "symbols": ["601318"]}, "first")
    item = result["data"]["items"][0]
    assert item["state"] == "ready"
    context = {
        "id": "live",
        "message_id": "followup",
        "chat": "chat",
        "sender": "alice",
    }
    bot = SimpleNamespace(
        valuation=jobs,
        _active_turns={"live": context},
        _turn_context=SimpleNamespace(current=context),
        _reply=Mock(return_value=True),
        _audit=Mock(),
        settings=SimpleNamespace(conversation_timeout_seconds=300),
    )
    return bot, context, scope, item["snapshot_id"]


def test_ambiguous_zero_padding_prompts_without_calculation(owner):
    bot, turn, _, key = owner
    jobs = bot.valuation
    with jobs.store.connection() as db:
        db.execute("UPDATE valuation_snapshots SET symbol='0006.HK' WHERE id=?", (key,))
    before = len(jobs.store.list())
    assert recent_pdf(bot, turn, "贴个000006的估值报告pdf呀")
    reply = bot._reply.call_args.args[1]
    assert "0006.HK" in reply and "000006.SZ" in reply
    assert not recent_pdf(bot, turn, "000006.SZ PDF")
    assert not recent_pdf(bot, turn, "深市000006估值报告PDF")
    assert not recent_pdf(bot, turn, "重新估值港股00006 PDF")
    assert not recent_pdf(bot, turn, "00006 00883 PDF")
    assert not recent_pdf(bot, turn, "别发00006 PDF")
    assert not recent_pdf(bot, turn, "00006 PDF 发到邮箱")
    turn["sender"] = "other"
    assert not recent_pdf(bot, turn, "贴个000006的估值报告pdf呀")
    assert len(jobs.store.list()) == before
    bot._reply.assert_called_once()


def test_dated_report_survives_engine_change_but_live_cache_does_not(owner, now):
    bot, _, scope, key = owner
    jobs = bot.valuation
    original = jobs.runner.fingerprint()
    (jobs.runner.engine / "xborder/__init__.py").write_text('__version__="2.0.0"')
    assert jobs.snapshots.by_id(scope, key, jobs.runner.fingerprint(), now) is None
    jobs.runner.python = jobs.runner.engine / "absent"
    assert _validate_snapshot(jobs, scope, key)["model_fingerprint"] == original


def test_original_package_survives_close_only_for_dated_report(owner, monkeypatch, now):
    bot, _, scope, key = owner
    jobs = bot.valuation

    def cutoff(code, end, *, as_of):
        return SimpleNamespace(
            effective_end=date(2026, 12, 11) if as_of == now else date(2026, 12, 14)
        )

    monkeypatch.setattr("src.valuation.contracts.resolve_market_data_cutoff", cutoff)
    later = now + timedelta(hours=1)
    monkeypatch.setattr("src.valuation.reports.utcnow", lambda: later)
    fingerprint = jobs.runner.fingerprint()
    assert jobs.snapshots.by_id(scope, key, fingerprint, later) is None
    assert _validate_snapshot(jobs, scope, key)["quote_as_of"] == "2026-12-11"
    with pytest.raises(Rejected, match="snapshot_invalid"):
        _validate_snapshot(jobs, "other", key)
    assert (
        jobs.snapshots.by_id(
            scope, key, fingerprint, now + timedelta(days=1), original_report=True
        )
        is None
    )
    (jobs.runner.root / key / "report.md").write_text("tampered", encoding="utf8")
    with pytest.raises(Rejected, match="snapshot_invalid"):
        _validate_snapshot(jobs, scope, key)


@pytest.mark.parametrize(
    "text", ["贴个601318的估值报告pdf呀", "上一份PDF", "601318.SS PDF"]
)
def test_preview_same_snapshot_even_after_foreground_timeout(owner, monkeypatch, text):
    bot, turn, _scope, key = owner
    turn["original_text"] = text
    jobs = bot.valuation

    def render(view, folder, *args):
        for name in ("report.html", "report.pdf", "scenario.png", "preview.png"):
            (folder / name).write_bytes(name.encode())

    monkeypatch.setattr("src.valuation.renderer.render", render)
    monkeypatch.setattr("src.valuation.reports.FOREGROUND_SECONDS", 0)
    jobs.reports.transport = Mock(
        return_value={"status": "delivered", "message_id": "mock"}
    )
    assert recent_pdf(bot, turn, text)
    response = turn["valuation_report_result"]
    assert response["state"] == "requires_confirmation"
    assert response["data"]["snapshot_id"] == key
    assert jobs.reports.transport.call_args.args[1] == "preview.png"
    assert not any(r["job_id"] == "valuation.send" for r in jobs.store.list())
    assert len([r for r in jobs.store.list() if r["job_id"] == "valuation.export"]) == 1
    assert [a["name"] for a in response["data"]["attachments"]] == [
        "scenario.png",
        "report.pdf",
    ]
