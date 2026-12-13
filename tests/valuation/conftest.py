"""Reduced 2026-12-13 local export. Preserve quote precision, rehash reduced files."""

import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.core.execution import ExecutionRuntime, ExecutionStore
from src.valuation import VERSION
from src.valuation.contracts import ARTIFACTS
from src.valuation.jobs import ValuationJobs
from src.valuation.runner import ExportRunner

FIXTURE = Path(__file__).parent / "fixtures"


@pytest.fixture
def now():
    return datetime(2026, 12, 13, 1, tzinfo=timezone.utc)


@pytest.fixture
def receipt():
    return {
        "product": "stock",
        "symbol": "601318.SS",
        "producer_version": VERSION,
        "artifacts": ARTIFACTS,
        "warnings": [],
        "message": None,
        "error_code": None,
        "published": True,
        "status": "ok",
    }


@pytest.fixture
def package(tmp_path):
    folder = shutil.copytree(FIXTURE, tmp_path / "package")
    for path in folder.iterdir():
        path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
    return folder


@pytest.fixture
def runner(tmp_path, receipt, package):
    # A separate Python process replays the fixed files; no network or host imports.
    engine = tmp_path / "engine"
    module = engine / "xborder"
    module.mkdir(parents=True)
    (engine / "requirements.txt").touch()
    (module / "__init__.py").write_text('__version__ = "1.5.1"', encoding="utf8")
    (engine / "receipt").write_text(json.dumps(receipt), encoding="utf8")
    (module / "__main__.py").write_text(
        """
import sys,os,shutil,time,json
from pathlib import Path
assert 'TEK_PRIVATE_TEST' not in os.environ
op,symbol,flag,envelope,flag2,report,*rest=sys.argv[1:]
assert (op,flag,flag2)==('export','--json','--out')
out=Path(envelope).parent
assert Path(report)==out/'report.md' and not out.exists()
Path(out.name+'.started').write_text(json.dumps([symbol,rest,os.getpid()]))
if Path("slow").exists():
    time.sleep(30)
if Path("fail").exists():
    print(json.dumps(dict(json.loads(Path('receipt').read_text()),status="error",published=False,
      artifacts=None,error_code="calculation_error",message="private error")))
    sys.exit(1)
shutil.copytree(Path('../package'),out)
print(Path('receipt').read_text())
""",
        encoding="utf8",
    )
    return ExportRunner(Path(sys.executable), engine, tmp_path / "snapshots")


@pytest.fixture
def jobs(runner, tmp_path, monkeypatch, now):
    monkeypatch.setattr("src.valuation.snapshots.utcnow", lambda: now)
    monkeypatch.setattr("src.valuation.jobs.utcnow", lambda: now)
    runtime = ExecutionRuntime(ExecutionStore(tmp_path / "runs.sqlite3"))
    jobs = ValuationJobs(runtime, runner)
    runtime.start()
    yield jobs
    runtime.stop(timeout=4)
