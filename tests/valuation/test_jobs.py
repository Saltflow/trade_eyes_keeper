import json
import time
from datetime import timedelta
from uuid import uuid4

import psutil
import pytest

from src.valuation import TIMEOUT_SECONDS, Rejected
from src.valuation.contracts import validate_request
from src.valuation.jobs import ValuationJobs


def request(*symbols, **kwargs):
    return validate_request(
        {"op": "get", "symbols": list(symbols or ["601318"]), **kwargs}
    )


def get(jobs, args=None, message=None):
    return jobs.query("owner", "r", args or request(), message or uuid4().hex)


def started(runner, n=1):
    until = time.monotonic() + 5
    while time.monotonic() < until:
        files = list(runner.engine.glob("*.started"))
        if len(files) >= n:
            return files
        time.sleep(0.02)
    pytest.fail("process never started")


def test_idle_limit_and_queue(jobs, runner, monkeypatch):
    assert TIMEOUT_SECONDS == 600
    assert jobs.runtime.lane_workers["valuation"] == 2
    assert not runner.root.exists()
    assert get(jobs, request("BRKB"))["state"] == "needs_clarification"
    assert get(jobs, request("510880"))["state"] == "unsupported"
    with pytest.raises(Rejected, match="duplicate_symbol"):
        get(jobs, request("BRK.B", "BRK-B"))
    assert not runner.root.exists()
    monkeypatch.setattr("src.valuation.jobs.FOREGROUND_SECONDS", 0.01)
    (runner.engine / "slow").touch()
    before = time.monotonic()
    job = get(jobs, request("601318", "AAPL", "MSFT", "TSLA", "BRK-B"), "one")
    assert time.monotonic() - before < 3
    assert job["state"] in {"queued", "running"}
    assert job["data"]["total_symbols"] == 5
    files = started(runner, 2)
    with pytest.raises(Rejected, match="symbol_limit"):
        get(jobs, request("GOOG"), "one")
    assert len(files) == 2
    assert sum(row["status"] == "running" for row in jobs.store.list()) == 2
    args = {"op": "status", "job_id": job["job_id"]}
    assert get(jobs, args)["state"] == "running"
    for op in ["status", "cancel"]:
        with pytest.raises(Rejected, match="job_not_found"):
            jobs.query("other", "r", {**args, "op": op}, "m")
    assert get(jobs, {**args, "op": "cancel"})["state"] == "cancelled"
    assert get(jobs, args)["state"] == "cancelled"
    pids = [json.loads(path.read_bytes())[2] for path in files]
    for pid in pids:
        if psutil.pid_exists(pid):
            psutil.Process(pid).wait(4)
    assert not any(psutil.pid_exists(pid) for pid in pids)
    assert len(started(runner)) == 2


def test_success_shared_and_restart(jobs, runner, monkeypatch):
    monkeypatch.setenv("TEK_PRIVATE_TEST", "must never leak")
    first = jobs.submit("owner", "one", request())
    second = jobs.submit("owner", "two", request(scenarios=["low"]))
    assert first != second
    assert get(jobs, {"op": "cancel", "job_id": first})["state"] == "cancelled"
    response = get(jobs, request(scenarios=["low"]), "two")
    assert response["state"] == "ready"
    item = response["data"]["items"][0]
    assert list(item["scenarios"]) == ["low"]
    assert not item["cache_hit"]
    assert len(started(runner)) == 1
    fresh = ValuationJobs(jobs.runtime, runner)
    for op in ("status", "cancel"):
        assert get(fresh, {"op": op, "job_id": second})["data"] == response["data"]
    assert len(started(runner)) == 1


def test_cache_refresh_ttl_and_integrity(jobs, runner, now):
    first = get(jobs)["data"]["items"][0]
    second = get(jobs, request(hurdles=[0.07]))["data"]["items"][0]
    assert second["cache_hit"] and first["snapshot_id"] == second["snapshot_id"]
    assert first["published_at"] == second["published_at"]
    assert len(started(runner)) == 1
    lookup = jobs.snapshots.latest
    fingerprint = runner.fingerprint()
    key = ("owner", "601318.SS", fingerprint)
    assert lookup(*key, now + timedelta(hours=24, microseconds=-1))
    assert lookup(*key, now + timedelta(hours=24)) is None
    assert lookup("owner", "601318.SS", "changed", now) is None
    assert lookup("else", "601318.SS", fingerprint, now) is None
    assert len(started(runner)) == 1
    (runner.engine / "fail").touch()
    failed = get(jobs, request(refresh=True))
    assert failed["error"]["code"] == "calculation_error"
    assert "private error" not in str(failed)
    assert lookup(*key, now)["snapshot_id"] == first["snapshot_id"]
    (runner.engine / "fail").unlink()
    third = get(jobs, request(refresh=True))["data"]["items"][0]
    assert third["snapshot_id"] != first["snapshot_id"] and not third["cache_hit"]
    assert len(started(runner)) == 3
    assert json.loads(
        (runner.engine / (third["snapshot_id"] + ".started")).read_bytes()
    )[1] == ["--refresh"]
    assert lookup(*key, now)["snapshot_id"] == third["snapshot_id"]
    (runner.root / third["snapshot_id"] / "report.md").write_bytes(b"tampered")
    assert get(jobs)["error"]["code"] == "hash_mismatch"
    assert len(started(runner)) == 3


def test_timeout_and_no_replay(jobs, runner, monkeypatch):
    monkeypatch.setattr("src.valuation.jobs.TIMEOUT_SECONDS", 0.8)
    (runner.engine / "slow").touch()
    first = get(jobs, message="one")
    assert first["state"] == "timed_out"
    pid = json.loads(started(runner)[0].read_bytes())[2]
    assert not psutil.pid_exists(pid)
    assert get(jobs, message="one") == first
    assert len(started(runner)) == 1
    assert not list(runner.root.glob("*/envelope.json"))


@pytest.mark.parametrize("version", ["1.8.1", "2.0.0"])
def test_unchanged_stock_contract_accepts_new_release(
    jobs, runner, package, receipt, version, relabel_producer
):
    (runner.engine / "xborder/__init__.py").write_text(f'__version__="{version}"')
    relabel_producer(package, receipt, version)
    (runner.engine / "receipt").write_text(json.dumps(receipt))
    item = get(jobs)["data"]["items"][0]
    assert item["state"] == "ready" and item["producer_version"] == version
    assert get(jobs)["data"]["items"][0]["cache_hit"]


def test_receipt_cannot_claim_a_different_producer(jobs, runner, receipt):
    receipt["producer_version"] = "1.8.1"
    (runner.engine / "receipt").write_text(json.dumps(receipt))
    assert get(jobs)["error"]["code"] == "version_mismatch"


def test_engine_availability(jobs, runner):
    runner.python = runner.engine / "absent"
    assert get(jobs)["error"]["code"] == "engine_unavailable"
    assert not runner.root.exists()


def test_no_path_injection(runner):
    for symbol, out in [("../BAD", uuid4().hex), ("601318.SS", "../bad")]:
        with pytest.raises(Rejected):
            runner.export(symbol, out, False, time.monotonic() + 5, lambda: False)
    assert not runner.root.exists()


def test_owner_lost_after_publication_recovers_without_export(jobs, runner):
    response = get(jobs)
    assert response["state"] == "ready"
    with jobs.store.connection() as db:
        db.execute(
            "UPDATE execution_runs SET status='unknown',result=NULL,reason='owner_offline'"
        )
    recovered = get(jobs, {"op": "status", "job_id": response["job_id"]})
    assert recovered == response
    assert len(started(runner)) == 1


def test_disabled_and_contended_admission(jobs, monkeypatch):
    jobs.runtime.disable("valuation")
    with pytest.raises(Rejected, match="denied"):
        get(jobs)
    jobs.runtime.enable("valuation")
    monkeypatch.setattr("src.valuation.jobs.ADMISSION_SECONDS", 0.05)
    with jobs.store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(Rejected, match="admission_busy"):
            get(jobs)
    assert jobs.store.list() == []


def test_new_source_version_invalidates_cache(jobs, runner, now):
    import hashlib

    response = get(jobs)
    item = response["data"]["items"][0]
    env = json.loads((runner.root / item["snapshot_id"] / "envelope.json").read_bytes())
    key = hashlib.sha256((env["sources"][0]["url"] + "?{}").encode()).hexdigest()[:24]
    cache = runner.root / "cache"
    cache.mkdir()
    (cache / (key + ".cache.json")).write_text(
        json.dumps({"meta": {"sha256": "0" * 64}})
    )
    assert (
        jobs.snapshots.latest("owner", "601318.SS", runner.fingerprint(), now) is None
    )
    assert len(started(runner)) == 1
