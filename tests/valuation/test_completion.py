import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.core.execution import ExecutionRuntime
from src.core.execution_health import HealthReporter
from src.core.runtime_service import RuntimeService
from src.interactive.feishu_app import FeishuApp
from src.valuation import Rejected
from src.valuation.completion import deliver, ready_jobs
from src.valuation.contracts import read_receipt
from src.valuation.jobs import ValuationJobs
from src.valuation.reports import scope_for

SCOPE = scope_for("original", "sender")


@pytest.mark.parametrize(
    "symbol,env_name,total",
    [("G3B.SI", "XBORDER_G3B_EVENTS", 3), ("C38U.SI", "XBORDER_SGX_DISCLOSURES", 2)],
)
def test_sgx_directory_and_close_are_scoped(
    runner, monkeypatch, symbol, env_name, total
):
    from datetime import datetime

    provider = Mock(observed_at=datetime.fromisoformat("2026-12-30T18:00:00+08:00"))
    provider.fetch.return_value = [
        {
            "document_id": day,
            "date": day,
            "published_at": day,
            "url": "https://links.sgx.com/",
            "type": category,
            "title": "Notice",
            "security_identity": {"isin_code": "ISIN"},
            "source_record": "must not pass",
        }
        for day, category in [
            ("2026-12-01", "General"),
            ("2026-05-01", "Cash Dividend/ Distribution"),
            ("2026-04-01", "General"),
        ]
    ]
    monkeypatch.setattr(
        "src.data.sgx_disclosures.SGXDisclosureProvider", Mock(return_value=provider)
    )
    monkeypatch.setattr(
        "src.data.sgx.SGXSource.valuation_close", lambda self, code: {"code": code}
    )
    popen = Mock()
    popen.return_value.returncode = 0
    popen.return_value.__enter__ = Mock(return_value=popen.return_value)
    popen.return_value.__exit__ = Mock(return_value=False)
    popen.return_value.communicate.return_value = (b"", None)
    monkeypatch.setattr("subprocess.Popen", popen)
    runner._run(["export", symbol], time.monotonic() + 30, lambda: False)
    env = popen.call_args.kwargs["env"]
    data = json.loads(env[env_name])
    assert data["symbol"] == symbol and len(data["rows"]) == total
    assert "source_record" not in env[env_name]
    assert data["start"] == ("2025-11-01" if total == 3 else "2026-04-01")
    provider.fetch.side_effect = ValueError("incomplete")
    with pytest.raises(Rejected, match="stale_source"):
        runner._run(["export", symbol], time.monotonic() + 30, lambda: False)
    assert popen.call_count == 1


def ask(jobs, symbols=None):
    with jobs.store.connection() as db:
        db.execute(
            "CREATE TABLE conversation_turns(message_id,chat,sender,status,question)"
        )
        db.execute(
            "INSERT INTO conversation_turns VALUES ('msg','original','sender','running','估值')"
        )
    return jobs.query(
        SCOPE, "req", {"op": "get", "symbols": symbols or ["601318"]}, "msg"
    )


def app_context(jobs):
    app = Mock()
    app.gate.is_allowed.side_effect = lambda chat: chat == "original"
    app.send_personal_message.return_value = {
        "outcome": "sent",
        "platform_message_id": "receipt",
    }
    assistant = SimpleNamespace(valuation=jobs, redact=lambda text: text)
    return app, assistant


@pytest.mark.parametrize("version", ["1.7.3", "1.8.0", "1.8.1", "2.0.0"])
def test_quote_receipt_distinguishes_refusal_from_unknown_fields(receipt, version):
    symbol = receipt["symbol"]
    receipt.update(producer_version=version, caveats=[{"code": "AH_SOURCE"}])
    assert read_receipt(0, json.dumps(receipt).encode(), symbol) == receipt
    receipt.update(
        published=False,
        artifacts=None,
        status="error",
        error_code="ah_quote_unavailable",
        message="腾讯 HTTP 501，Yahoo HTTP 403，https://invalid/?token=unsafe",
        caveats=[{"code": "AH_UNAVAILABLE", "original_input": symbol}],
    )
    with pytest.raises(Rejected, match="market_data_missing") as exc:
        read_receipt(1, json.dumps(receipt).encode(), symbol)
    assert "501" in exc.value.error["message"] and "unsafe" not in str(exc.value.error)
    receipt["caveats"][0]["original_input"] = "OTHER"
    with pytest.raises(Rejected, match="invalid_receipt"):
        read_receipt(1, json.dumps(receipt).encode(), symbol)


def test_export_passes_calendar_day_only_to_matching_equities(runner, monkeypatch, now):
    import subprocess
    from datetime import date

    cutoff = Mock(return_value=SimpleNamespace(effective_end=date(2026, 12, 11)))
    monkeypatch.setattr("src.data.market_calendar.resolve_market_data_cutoff", cutoff)
    popen = Mock()
    proc = Mock(returncode=0)
    proc.communicate.return_value = (b"", None)
    popen.return_value = proc
    proc.__enter__ = Mock(return_value=proc)
    proc.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setenv("XBORDER_HK_CLOSED_SESSION", "unexpected")
    monkeypatch.setenv("XBORDER_US_CLOSED_SESSION", "unexpected")
    for symbol in ("0006.HK", "601318.SS", "NVDA", "BRK-B", "BRK-A"):
        runner._run(["export", symbol], time.monotonic() + 5, lambda: False)
        key = popen.call_args.kwargs["env"].get("XBORDER_HK_CLOSED_SESSION")
        assert key == ("0006.HK:2026-12-11" if symbol.endswith(".HK") else None)
        us = popen.call_args.kwargs["env"].get("XBORDER_US_CLOSED_SESSION")
        assert us == (f"{symbol}:2026-12-11" if symbol in ("NVDA", "BRK-B") else None)
    assert cutoff.call_count == 3
    cutoff.assert_any_call("BRK-B", date.max)
    cutoff.assert_any_call("0006", date.max)
    cutoff.assert_any_call("NVDA", date.max)


def test_followup_recovers_after_restart_and_uses_one_receipt(
    jobs, runner, monkeypatch
):
    monkeypatch.setattr("src.valuation.jobs.FOREGROUND_SECONDS", 0)
    result = ask(jobs)
    assert result["data"]["notify_on_completion"]
    job = result["job_id"]
    for run in jobs._runs(SCOPE, job)[1]:
        jobs.runtime.wait(run["id"], timeout=30)
    with jobs.store.connection() as db:
        assert not ready_jobs(db)
        db.execute("UPDATE conversation_turns SET status='completed'")
        assert ready_jobs(db) == [job]
    jobs.runtime.stop(timeout=4)
    runtime = ExecutionRuntime(jobs.store)
    jobs = ValuationJobs(runtime, runner)
    _, assistant = app_context(jobs)
    app = FeishuApp({"interactive": {"feishu": {"allowed_chat_ids": ["original"]}}})
    app._assistant = assistant
    app.gate = SimpleNamespace(is_allowed=lambda chat: chat == "original")
    monkeypatch.setattr(app, "_can_send", lambda: True)
    monkeypatch.setattr(app, "get_tenant_token", lambda: "local-token")
    post = Mock()
    post.return_value.status_code = 200
    post.return_value.json.return_value = {"code": 0, "data": {"message_id": "receipt"}}
    monkeypatch.setattr("src.interactive.feishu_app.requests.post", post)
    service = object.__new__(RuntimeService)
    service.bots = {"feishu": SimpleNamespace(app=app)}
    service.config = {"interactive": {"feishu": {"health_alert_chat_id": "ops"}}}
    reporter = HealthReporter(runtime, service._send_health_notice)
    runtime.start()
    reporter.start()
    try:
        for _ in range(3):
            reporter.observe({})
        until = time.monotonic() + 5
        while time.monotonic() < until:
            with jobs.store.connection() as db:
                row = db.execute(
                    "SELECT state,result FROM execution_health_outbox WHERE event_key=?",
                    ("valuation:" + job,),
                ).fetchone()
                if row and row[0] == "sent":
                    break
            time.sleep(0.02)
        assert row and json.loads(row[1])["message_id"] == "receipt"
        card = post.call_args.kwargs["json"]
        route, text = card["receive_id"], card["content"]
        assert route == "original" and "基准" in text and "快照" in text
        assert job in text
        reporter.observe({})
        post.assert_called_once()
        with jobs.store.connection() as db:
            db.execute("UPDATE conversation_turns SET sender='another'")
        assert deliver(assistant, app, job)["outcome"] == "failed"
        post.assert_called_once()
    finally:
        reporter.stop()
        runtime.stop(timeout=4)


def test_multi_failure_waits_for_all_and_never_exposes_raw_errors(
    jobs, runner, monkeypatch
):
    monkeypatch.setattr("src.valuation.jobs.FOREGROUND_SECONDS", 0)
    (runner.engine / "fail").touch()
    job = ask(jobs, ["601318", "BRKB"])["job_id"]
    for run in jobs._runs(SCOPE, job)[1]:
        jobs.runtime.wait(run["id"], timeout=30)
    with jobs.store.connection() as db:
        db.execute("UPDATE conversation_turns SET status='completed'")
        assert ready_jobs(db) == [job]
        db.execute("UPDATE valuation_followups SET queued=1")
    app, assistant = app_context(jobs)
    assert deliver(assistant, app, job)["outcome"] == "sent"
    text = app.send_personal_message.call_args.args[1]
    assert (
        "601318" in text
        and "BRKB" in text
        and "未能出价" in text
        and "private" not in text
    )


def test_missing_platform_message_id_is_unknown(jobs, monkeypatch):
    monkeypatch.setattr("src.valuation.jobs.FOREGROUND_SECONDS", 0)
    job = ask(jobs)["job_id"]
    for run in jobs._runs(SCOPE, job)[1]:
        jobs.runtime.wait(run["id"], timeout=30)
    with jobs.store.connection() as db:
        db.execute("UPDATE conversation_turns SET status='completed'")
        db.execute("UPDATE valuation_followups SET queued=1")
    app, assistant = app_context(jobs)
    app.send_personal_message.return_value = {"outcome": "sent"}
    assert deliver(assistant, app, job)["outcome"] == "unknown"
    app.send_personal_message.assert_called_once()


def test_immediate_or_cancelled_never_enqueued(jobs, runner, monkeypatch):
    first = ask(jobs)
    assert first["state"] == "ready"
    with jobs.store.connection() as db:
        assert not db.execute("SELECT 1 FROM valuation_followups").fetchone()
    monkeypatch.setattr("src.valuation.jobs.FOREGROUND_SECONDS", 0)
    (runner.engine / "slow").touch()
    job = jobs.query(SCOPE, "r", {"op": "get", "symbols": ["AAPL"]}, "msg")["job_id"]
    jobs.query(SCOPE, "r", {"op": "cancel", "job_id": job}, "msg2")
    with jobs.store.connection() as db:
        db.execute("UPDATE conversation_turns SET status='completed'")
        assert not ready_jobs(db)


@pytest.mark.parametrize(
    ("detail", "code"),
    [
        ("[hk_shares] private", "share_evidence_missing"),
        ("[hk_close] private", "market_data_missing"),
        ("[us_shares] private", "us_shares"),
        ("[us_close] private", "us_close"),
        ("[us_listing] private", "us_listing"),
        ("[us_currency] private", "us_currency"),
        (
            "403 Client Error https://query1.finance.yahoo.com/v8/finance/chart/private",
            "chart_forbidden",
        ),
    ],
)
def test_upstream_detail_is_actionable_and_sanitized(receipt, detail, code):
    receipt.update(
        status="error",
        published=False,
        artifacts=None,
        error_code="calculation_error",
        message=detail,
    )
    with pytest.raises(Rejected, match=code) as caught:
        read_receipt(1, json.dumps(receipt).encode(), receipt["symbol"])
    assert "private" not in caught.value.error["message"]
    assert not caught.value.error["retryable"]


def test_quote_sources_visible_without_raw_error(receipt):
    from src.valuation.completion import _summary

    receipt.update(
        status="error",
        published=False,
        artifacts=None,
        error_code="calculation_error",
        message="[ah_close] 腾讯 HTTP 429，Yahoo HTTP 403，东方财富 HTTP 501 private",
    )
    with pytest.raises(Rejected, match="market_data_missing") as caught:
        read_receipt(1, json.dumps(receipt).encode(), receipt["symbol"])
    text = _summary({"state": "failed", "error": caught.value.error})
    assert (
        "腾讯 HTTP 429" in text
        and "Yahoo HTTP 403" in text
        and "东方财富 HTTP 501" in text
        and "private" not in text
    )
    note = "同行 0002.HK 取数失败，已跳过，仅影响同行比较。"
    text = _summary(
        {
            "state": "ready",
            "quote_as_of": "2026-12-14",
            "currency": "HKD",
            "scenarios": {},
            "warnings": [note],
            "snapshot_id": "example",
        }
    )
    assert note in text
