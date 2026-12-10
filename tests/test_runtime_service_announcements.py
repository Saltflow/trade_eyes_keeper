"""S6 host assembly: temporary SQLite, local executor, no external effects."""

import json
import smtplib
import threading
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from src.core import runtime_service as host_module
from src.core.execution import ExecutionRuntime, ExecutionStore
from src.triggers import announcement_runtime as announcements
from tests.triggers.test_announcement_admission import SLOT
from tests.triggers.test_announcement_service import (
    FakeFetcher,
    official_title,
    register,
)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("S6 must not fetch, render, send or use a production database")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(smtplib, "SMTP", forbidden)
    monkeypatch.setattr(smtplib, "SMTP_SSL", forbidden)
    from src.data.announcement_fetcher import AnnouncementFetcher
    from src.triggers import announcement_submit

    monkeypatch.setattr(AnnouncementFetcher, "__init__", forbidden)
    monkeypatch.setattr(announcement_submit, "submit_report", forbidden)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    config = {"storage": {"data_dir": str(tmp_path)}, "interactive": {}}
    execution = ExecutionRuntime(ExecutionStore(tmp_path / "execution.sqlite"))
    scheduler = Mock()
    monkeypatch.setattr(host_module, "ScheduleManager", lambda *a, **k: scheduler)
    service = host_module.RuntimeService(
        config, execution_runtime=execution, bot_factory=lambda *a: {},
        register_reports=False,
    )
    original = announcements.AnnouncementRuntime
    # Arm a future timer, never accidentally fire against the wall clock.
    clock = SimpleNamespace(now=datetime.fromisoformat("2099-01-01T12:00:00+08:00"))
    factory, submit = Mock(), Mock(return_value="synthetic-report-run")
    constructed = []

    def build(config, runtime, **kwargs):
        assert not runtime.running
        assert kwargs["store_path"] == execution.store.path
        from src.core.config_store import DEFAULT_CONFIG_PATH

        assert kwargs["config_path"] == DEFAULT_CONFIG_PATH
        instance = original(
            config, runtime, clock=lambda: clock.now, fetcher_factory=factory, **kwargs
        )
        instance.submit = submit
        constructed.append(instance)
        return instance

    monkeypatch.setattr(announcements, "AnnouncementRuntime", build)
    return SimpleNamespace(
        host=service, execution=execution, clock=clock, factory=factory,
        submit=submit, constructed=constructed, config=config, scheduler=scheduler,
        runtime_class=original,
    )


def status(s):
    return host_module.read_service_status(s.config)


def execute_slot(s):
    s.clock.now = SLOT
    run = s.execution.submit(
        announcements.JOB_ID, {"slot_at": SLOT.isoformat()},
        request_id="synthetic-slot", source="test",
    )
    return s.execution.wait(run, timeout=10)


def test_disabled_never_constructs_or_registers(setup):
    s = setup
    s.config["announcements"] = {"trigger_enabled": False}

    def started():
        assert not s.constructed
        assert not s.execution.is_registered("announcements")
        h = status(s)["module_health"]["announcements"]
        assert not h["configured_enabled"] and not h["enabled"]
        assert status(s)["ready"]
        s.host.stop()

    s.host.run(on_started=started)
    s.factory.assert_not_called()
    s.submit.assert_not_called()
    with s.execution.store.connection() as db:
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'announcement_%'"
        ).fetchall()


@pytest.mark.parametrize("explicit", [False, True])
def test_enabled_empty_rule_set_has_zero_fetch_or_submit(setup, explicit):
    s = setup
    if explicit:
        s.config["announcements"] = {"trigger_enabled": True}

    def started():
        assert s.execution.running and s.host.announcement_runtime.started
        assert execute_slot(s)["status"] == "succeeded"
        s.host._write_status("running")
        h = status(s)["module_health"]["announcements"]
        assert h["enabled"] and h["started"] and h["last_error"] is None
        assert h["last_slot_at"] == SLOT.isoformat()
        assert h["last_summary"]["fetch_call_count"] == 0
        assert status(s)["ready"]
        s.host.stop()
        assert not s.host.announcement_runtime.started

    s.host.run(on_started=started)
    s.factory.assert_not_called()
    s.submit.assert_not_called()
    assert status(s)["state"] == "stopped"
    assert not status(s)["module_health"]["announcements"]["started"]


def test_rule_slot_submits_once_then_stop_fences_work(setup):
    s = setup
    fetcher = FakeFetcher([official_title("P"), official_title("N")])
    s.factory.return_value = fetcher

    def started():
        module = s.host.announcement_runtime
        register(module.store)
        assert execute_slot(s)["status"] == "succeeded"
        assert execute_slot(s)["status"] == "succeeded"
        s.submit.assert_called_once()
        payload, request_id = s.submit.call_args.args
        assert payload["request_id"] == request_id
        assert payload["documents"][0]["title"] == official_title("P")["title"]
        assert fetcher.calls[0][0] == ["000958"]
        s.host.stop()
        module._timer()  # A callback already dispatched before shutdown is harmless.
        result = module._run_job(
            {"slot_at": SLOT.isoformat()},
            SimpleNamespace(cancel_event=threading.Event()),
        )
        assert result.reason == "announcement_job_stopped"
        assert s.execution.module_status("announcements")["enabled"]
        s.submit.assert_called_once()
        s.factory.assert_called_once()

    s.host.run(on_started=started)


@pytest.mark.parametrize("stage", ["construct", "start"])
def test_module_failure_marks_host_failed_and_cleans_up(setup, monkeypatch, stage):
    s = setup
    build = announcements.AnnouncementRuntime

    def broken(*args, **kwargs):
        if stage == "construct":
            raise RuntimeError("synthetic constructor error")
        instance = build(*args, **kwargs)
        start = instance.start

        def broken_start():
            start()
            raise RuntimeError("synthetic start error")

        instance.start = broken_start
        return instance

    monkeypatch.setattr(announcements, "AnnouncementRuntime", broken)
    started = Mock()
    with pytest.raises(RuntimeError, match="synthetic"):
        s.host.run(on_started=started)
    started.assert_not_called()
    snapshot = status(s)
    assert snapshot["state"] == "failed" and not snapshot["ready"]
    phase = "announcement_registration" if stage == "construct" else "announcement_start"
    assert any(d["stage"] == phase for d in snapshot["diagnostics"])
    assert not s.execution.running
    assert not snapshot["module_health"]["announcements"]["started"]
    s.factory.assert_not_called()
    s.submit.assert_not_called()


@pytest.mark.parametrize("value", [None, "false", 0, 1, [], {}])
def test_non_boolean_flag_is_failed_not_truthy_enabled(setup, value):
    s = setup
    s.config["announcements"] = {"trigger_enabled": value}
    with pytest.raises(TypeError, match="boolean"):
        s.host.run()
    assert status(s)["state"] == "failed"
    assert not s.constructed


def test_slot_errors_are_visible_in_health_not_ready(setup):
    s = setup

    def started():
        module = s.host.announcement_runtime
        module.last_error = "synthetic source failure"
        module.diagnostics = ({"code": "announcement_job_failed"},)
        s.host._write_status("running")
        snapshot = status(s)
        assert not snapshot["ready"]
        assert snapshot["module_health"]["announcements"]["last_error"]
        assert any(
            issue["module_id"] == "announcements"
            for issue in snapshot["health_notifications"]["issues"]
        )
        module.last_error = ""
        s.host.stop()

    s.host.run(on_started=started)


def test_shutdown_preserves_restart_and_explicit_operator_disable(setup):
    s = setup
    s.host.run(on_started=s.host.stop)
    assert s.execution.store.module_status("announcements")["enabled"]
    # New process ownership is represented by a new executor over the same DB.
    next_execution = ExecutionRuntime(ExecutionStore(s.execution.store.path))
    # The factory asserts the same explicit path; it does not start an executor.
    module = s.runtime_class(
        s.config, next_execution, store_path=next_execution.store.path,
        config_path="unused-test-config.yaml",
        clock=lambda: s.clock.now,
    )
    module.start()
    assert module.started
    module.stop()  # Existing S4b explicit disable semantics are unchanged.
    assert not next_execution.module_status("announcements")["enabled"]
    module.start()
    assert not module.started


def test_old_trigger_order_health_and_shared_assistant_path(setup, monkeypatch):
    s = setup
    from src.triggers import runtime as legacy
    from src.triggers.store import TriggerStore

    trace = []
    trigger = Mock()
    trigger.start.side_effect = lambda: trace.append("trigger-start")
    trigger.health.return_value = {"legacy-snapshot": "unchanged"}
    monkeypatch.setattr(legacy, "TriggerRuntime", Mock(return_value=trigger))
    monkeypatch.setattr(host_module, "register_report_jobs", Mock())
    closed = threading.Event()
    assistant = SimpleNamespace(trigger_store=TriggerStore(s.execution.store.path))
    bot = SimpleNamespace(
        assistant=assistant, validate_config=lambda: None, run=closed.wait,
        pause_admission=lambda: trace.append("bot-pause"), stop=closed.set,
    )
    s.host.bot_factory = lambda *a: {"feishu": bot}
    s.host.register_reports = True
    build = announcements.AnnouncementRuntime

    def factory(*args, **kwargs):
        assert s.host.trigger_runtime is trigger
        module = build(*args, **kwargs)
        start, stop = module.start, module.stop

        def checked_start():
            assert s.execution.running and trace == ["trigger-start"]
            trace.append("announcement-start")
            start()

        def checked_stop(**kw):
            trace.append("announcement-stop")
            stop(**kw)

        module.start, module.stop = checked_start, checked_stop
        return module

    monkeypatch.setattr(announcements, "AnnouncementRuntime", factory)

    def started():
        assert s.host.announcement_runtime.store.path == assistant.trigger_store.path
        assert status(s)["module_health"]["triggers"] == trigger.health.return_value
        s.host.stop()

    s.host.run(on_started=started)
    assert trace.index("announcement-stop") < trace.index("bot-pause")
    trigger.start.assert_called_once()
    assert json.loads(s.host.status_path.read_text())["state"] == "stopped"


@pytest.mark.parametrize("method", ["health", "stop"])
def test_health_or_shutdown_failure_is_not_swallowed(setup, method):
    s = setup

    def started():
        def broken(*args, **kwargs):
            raise RuntimeError("synthetic announcement lifecycle failure")

        setattr(s.host.announcement_runtime, method, broken)
        if method == "health":
            s.host._write_status("running")
        else:
            s.host.stop()

    with pytest.raises(RuntimeError):
        s.host.run(on_started=started)
    assert status(s)["state"] == "failed" and not status(s)["ready"]
    assert not s.execution.running
    s.scheduler.stop.assert_called_once()
    assert status(s)["diagnostics"]
    if method == "stop":
        assert not s.host.announcement_runtime.started
        assert not s.execution.module_status("announcements")["enabled"]
    s.factory.assert_not_called()
    s.submit.assert_not_called()


def test_persisted_generation_change_does_not_start_during_construction(setup):
    s = setup
    from src.core.execution import JobSpec, ModuleSpec

    s.execution.store.apply(ModuleSpec(
        id="announcements", version="synthetic-old-version",
        jobs=(JobSpec(id=announcements.JOB_ID, handler=lambda *a: None),),
    ))
    s.host._configure_announcements()
    assert not s.host.announcement_runtime.started
    assert not s.execution.running
    assert announcements.TIMER_KEY not in s.execution._timers
    s.factory.assert_not_called()
    s.submit.assert_not_called()
