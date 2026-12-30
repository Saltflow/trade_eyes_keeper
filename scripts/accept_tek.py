"""Run isolated production-path acceptance. No public notification is emitted."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
WORKER = Path(__file__).with_name("tek_acceptance_worker.py")
# Bound hung public sources independently so one failure does not hide another.
# This ceiling includes cold-cache history, sequential disclosure throttles and PDF rendering.
JOB_TIMEOUT = 2400
# A single HKEX annual filing took 160s on the host. Serial downloads and
# throttled retries share a longer ceiling, separate from the report budget.
DISCLOSURE_TIMEOUT = 5400
RULE_TABLES = (
    "trigger_definitions",
    "trigger_state",
    "trigger_occurrences",
    "trigger_actions",
    "valuation_lines",
)


def failures(records, codes, numbers, valuations):
    from src.data.etf_valuation import ETF_VALUATION_REFERENCES

    issues = []

    def need(condition, scope, detail):
        if not condition:
            issues.append(f"{scope}/{detail}")

    def group(kind, report=None):
        return [
            r
            for r in records
            if r["kind"] == kind and (not report or r.get("report") == report)
        ]

    def exact(rows, wanted, scope):
        counts = Counter(row["code"] for row in rows)
        for code in set(wanted) | set(counts):
            need(counts[code] == (1 if code in wanted else 0), scope, code + "/count")

    need(codes and len(set(codes)) == len(codes), "pool", "invalid")
    need(len(group("pool")) == 3 + bool(valuations), "pool", "receipt_count")
    for r in group("exception"):
        issues.append(r["stage"] + "/" + r["error"])
    for r in group("pool"):
        need(r["codes"] == codes, "pool", "changed")
    for kind in ("daily", "brief"):
        results = group("report", kind)
        renders = group("render", kind)
        need(len(results) == len(renders) == 1, kind, "receipt_count")
        for r in results:
            need(
                r["status"] == "succeeded"
                and r["readiness"] == "ready"
                and r["errors"] == 0
                and not r["quote_issues"]
                and not r["announcement_issues"]
                and not r["gaps"],
                kind,
                "readiness",
            )
        for r in renders:
            need(
                r["transport"] == "captured"
                and r["channels"] == {"feishu": "captured", "email": "captured"}
                and r["card_rows"] == len(codes)
                and r["cards"]
                and r["html_bytes"],
                kind,
                "render",
            )
            if kind == "daily":
                need(r["pdf_pages"] and r["pdf_bytes"] and r["pdf_hash"], kind, "pdf")
                need(r["dividend_status"] == "available", kind, "dividend_calendar")
        rows = group("security", kind)
        exact(rows, codes, kind)
        for row in rows:
            scope = kind + "/" + row["code"]
            need(
                row["history_rows"] > 1 and row["history_end"] == row["expected"],
                scope,
                "history",
            )
            price = row["price"]
            need(
                row["quote"] in ("last_close", "realtime", "delayed")
                and row["as_of"]
                and row["source"]
                and type(price) in (int, float)
                and math.isfinite(price)
                and price > 0
                and not row["missing"],
                scope,
                "quote",
            )
            reference = ETF_VALUATION_REFERENCES.get(row["code"])
            if reference and reference.kind != "not_applicable":
                for field in ("pe", "pb"):
                    ratio = row.get(field)
                    need(
                        type(ratio) in (int, float)
                        and math.isfinite(ratio)
                        and ratio > 0,
                        scope,
                        field,
                    )
            need(row["card"] == 1 and row["email"], scope, "channel_rows")
            if kind == "daily":
                need(row["pdf"], scope, "pdf_row")
                coverage = row["dividends"]
                need(
                    {"announcement", "stored_corporate_action"} <= coverage.keys()
                    and all(v == "available" for v in coverage.values()),
                    scope,
                    "dividends",
                )
    catalogs = group("catalog")
    exact(catalogs, codes, "catalog")
    docs = group("document")
    for r in catalogs:
        code = r["code"]
        need(r["available"] and not r["error"] and not r["problems"], code, "catalog")
        parsed = [d for d in docs if d["code"] == code]
        need(
            r["selected"] > 0
            and (r.get("extended") or r["selected"] == r["count"])
            and len(parsed) == len({d["url"] for d in parsed}) == r["selected"],
            code,
            "document_count",
        )
    for doc in docs:
        need(
            doc["code"] in codes
            and doc["valid"]
            and doc.get("source_complete")
            and doc["chars"]
            and len(doc["sha256"]) == 64,
            doc["code"],
            "parse",
        )
    facts = group("facts")
    exact(facts, codes, "facts")
    closed = {
        r["code"] for r in group("security", "daily") if r["quote"] == "last_close"
    }
    for row in facts:
        need(row["coverage"] == "available", row["code"], "trigger_disclosure")
        need(
            row["as_of"]
            and (
                row["quote"] in ("available", "sampled")
                or (
                    row["quote"] == "stale"
                    and row.get("market_open") is False
                    and row["code"] in closed
                )
            ),
            row["code"],
            "trigger_price",
        )
    rules = group("rules")
    need(len(rules) == 1, "rules", "receipt")
    for rule in rules:
        need(
            sorted(rule["numbers"])
            == sorted(numbers)
            == sorted(o["number"] for o in rule["outcomes"]),
            "rules",
            "membership",
        )
        need(not rule["duplicates"], "rules", "duplicate")
        need(
            rule["checks"]
            and all(
                v["status"] == "available" and v["gaps"] == 0
                for v in rule["checks"].values()
            ),
            "rules",
            "source",
        )
        for o in rule["outcomes"]:
            if o["truth"] == "unknown":
                need(
                    o["reasons"]
                    and all(reason.endswith(":stale") for reason in o["reasons"]),
                    str(o["number"]),
                    "unknown",
                )
    values = group("valuation")
    exact(values, valuations, "valuation")
    if values:
        need(len({v.get("fingerprint") for v in values}) == 1, "valuation", "engine")
    for r in values:
        need(
            r["valid"]
            and r["bytes"] > 0
            and r["as_of"]
            and len(r["sha256"]) == 64
            and r.get("fingerprint")
            and r.get("format") == "pdf"
            and r.get("pages", 0) > 0,
            r["code"],
            r.get("error", "valuation"),
        )
    return sorted(set(issues))


def copy_inputs(root, dest, config):
    from src.core.report_execution import runtime_path

    for name in ("src", "scripts", "tests", "docs"):
        shutil.copytree(
            root / name,
            dest / name,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".env"),
        )
    bridge = root / "tools/feishu-pi"
    if bridge.is_dir():
        shutil.copytree(
            bridge,
            dest / "tools/feishu-pi",
            ignore=shutil.ignore_patterns(".env", ".npmrc", ".git"),
        )
    for name in ("main.py", "pyproject.toml", "ci_cd_deploy.py"):
        shutil.copy2(root / name, dest / name)
    (dest / "config").mkdir()
    shutil.copy2(root / "config/__init__.py", dest / "config")
    for original in (root / "config").glob("*.yaml"):
        shutil.copy2(original, dest / "config" / original.name)
    (dest / "data").mkdir()
    for original in (root / "data").glob("ref_portfolio_*.yaml"):
        shutil.copy2(original, dest / "data" / original.name)
    source = root / config.get("point_in_time_data", {}).get(
        "output_dir", "data/point_in_time"
    )
    if source.is_dir():
        shutil.copytree(source, dest / "data/point_in_time")
    dbpath = runtime_path(config).resolve()
    with sqlite3.connect(dbpath.as_uri() + "?mode=ro", uri=True) as db, sqlite3.connect(
        dest / "rules.db"
    ) as test:
        db.execute("BEGIN")
        for name in RULE_TABLES:
            test.execute(
                db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                    (name,),
                ).fetchone()[0]
            )
            rows = db.execute("SELECT * FROM " + name)
            test.executemany(
                "INSERT INTO "
                + name
                + " VALUES ("
                + ",".join("?" for _ in rows.description)
                + ")",
                rows,
            )
        numbers = [
            r[0]
            for r in db.execute(
                "SELECT number FROM trigger_definitions WHERE state='active'"
            )
        ]
        symbols = (
            [r[0] for r in db.execute("SELECT DISTINCT symbol FROM valuation_items")]
            if config.get("interactive", {})
            .get("feishu", {})
            .get("assistant", {})
            .get("valuation", {})
            .get("enabled")
            else []
        )
    (dest / ".tek-acceptance").touch()
    return sorted(numbers), sorted(symbols)


def execute(dest, config_path, symbols, records, issues):
    from src.valuation import TIMEOUT_SECONDS

    env = {
        k: v
        for k, v in os.environ.items()
        if k
        in {
            "PATH",
            "HOME",
            "LANG",
            "LC_ALL",
            "TEK_XBORDER_ENGINE",
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMP",
            "TZ",
        }
    }
    env.update(
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        SKIP_EMAIL="true",
        FEISHU_E2E_SEND="0",
    )
    from dotenv import dotenv_values

    contact = dotenv_values(config_path.with_name(".env"))
    for key in ("SEC_USER_AGENT", "EMAIL_SENDER"):
        if value := os.environ.get(key) or contact.get(key):
            env[key] = value
    config_path = dest / "config/config.yaml"
    (dest / "valuation.json").write_text(json.dumps(symbols))

    def check(stage):
        command = [
            sys.executable,
            "-B",
            str(dest / "scripts" / WORKER.name),
            stage,
            str(config_path),
        ]
        try:
            result = subprocess.run(
                command,
                cwd=dest,
                env=env,
                capture_output=True,
                timeout=(
                    DISCLOSURE_TIMEOUT
                    if stage == "disclosures"
                    else max(JOB_TIMEOUT, len(symbols) * TIMEOUT_SECONDS)
                    if stage == "valuation"
                    else JOB_TIMEOUT
                ),
                check=False,
            )
            if result.returncode:
                issues.append(f"{stage}/exit_{result.returncode}")
            output = result.stdout
        except (subprocess.TimeoutExpired, OSError) as exc:
            issues.append(f"{stage}/{type(exc).__name__}")
            output = getattr(exc, "stdout", None) or b""
        for line in output.splitlines():
            if line.startswith(b"{"):
                try:
                    row = json.loads(line)
                    if "kind" in row:
                        records.append(row)
                        if row["kind"] in ("render", "report", "exception"):
                            print(json.dumps(row, ensure_ascii=False), flush=True)
                        elif row.get("valid") is False:
                            print("invalid", row["kind"], row.get("code"), flush=True)
                except ValueError:
                    issues.append(f"{stage}/invalid_json")
        print(
            stage,
            "failed" if any(e.startswith(stage + "/") for e in issues) else "completed",
            flush=True,
        )

    # Separate report and export processes. Both announcement checks use
    # the same authority and run sequentially to respect provider limits.
    with ThreadPoolExecutor(max_workers=2) as pool:
        workers = [pool.submit(check, "reports")]
        if symbols:
            workers.append(pool.submit(check, "valuation"))
        check("rules")
        for worker in workers:
            worker.result()
    # On the 1.8 GiB host a full disclosure scan competes with XeTeX for
    # memory. Keep every source check, even when a preceding worker failed.
    check("disclosures")
    run_bridge(dest, env, records, issues)
    run_integration(dest, env, records, issues)


def run_bridge(dest, env, records, issues):
    """Run the protocol itself in Node. A skipped or empty suite is incomplete."""
    try:
        suite = subprocess.run(
            [
                "node",
                "--test",
                "--test-reporter=tap",
                "tools/feishu-pi/bridge.test.mjs",
            ],
            cwd=dest,
            env=env,
            capture_output=True,
            timeout=JOB_TIMEOUT,
            check=False,
        )
        summary = {}
        for line in suite.stdout.decode("utf8", "replace").splitlines():
            fields = line.split()
            if len(fields) == 3 and fields[0] == "#" and fields[2].isdigit():
                summary[fields[1]] = int(fields[2])
        records.append(
            {"kind": "pi_bridge", "counts": summary, "exit": suite.returncode}
        )
        if (
            suite.returncode
            or not summary.get("tests")
            or summary.get("pass") != summary["tests"]
            or any(
                summary.get(k) != 0 for k in ("fail", "cancelled", "skipped", "todo")
            )
        ):
            issues.append("pi_bridge/incomplete")
    except (subprocess.TimeoutExpired, OSError) as exc:
        issues.append("pi_bridge/" + type(exc).__name__)


def run_integration(dest, env, records, issues):
    # Keep the real source tests separate from the production candidate's cold cache.
    # Integration tests may supply their own isolated config. No delivery credentials.
    try:
        suite = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "pytest",
                "-o",
                "addopts=",
                "-o",
                "junit_family=legacy",  # Keep per-case source failure properties.
                "-q",
                "tests/integration",
                "tests/interactive/test_assistant_acceptance.py",
                "tests/interactive/test_assistant_harness.py",
                "tests/test_data_source_health.py",
                "--junitxml=integration.xml",
            ],
            cwd=dest,
            env=env,
            capture_output=True,
            timeout=JOB_TIMEOUT,
            check=False,
        )
        tests = list(ElementTree.parse(dest / "integration.xml").iter("testcase"))
        # Exclude arbitrary tracebacks, URLs and provider response bodies.
        incomplete = []
        details = []
        for test in tests:
            for status in ("skipped", "failure", "error"):
                if test.find(status) is None:
                    continue
                name = test.attrib["name"]
                incomplete.append(name)
                detail = {"name": name, "status": status}
                prop = test.find("properties/property[@name='etf_source_error']")
                if prop is not None:
                    error = prop.get("value", "")
                    if error.isascii() and error.isidentifier():
                        detail["etf_source_error"] = error
                details.append(detail)
                break
        records.append(
            {
                "kind": "integration",
                "count": len(tests),
                "incomplete": incomplete,
                "details": details,
                "cases": [t.attrib["name"] for t in tests],
            }
        )
        if suite.returncode or not tests or incomplete:
            issues.append("integration/incomplete")
            issues.extend("integration/" + item for item in incomplete)
    except (subprocess.TimeoutExpired, ElementTree.ParseError, OSError) as exc:
        issues.append("integration/" + type(exc).__name__)


def revision_id():
    if (ROOT / ".git").exists():
        paths = [
            "src",
            "scripts",
            "tests",
            "config/__init__.py",
            "tools/feishu-pi",
            "main.py",
            "ci_cd_deploy.py",
            "pyproject.toml",
        ]
        if not subprocess.check_output(["git", "status", "--porcelain", "--", *paths]):
            return subprocess.check_output(
                ["git", "rev-parse", "HEAD"], text=True
            ).strip()
    # An isolated candidate directory is not a released Git revision.
    digest = hashlib.sha256()
    for path in sorted(
        [
            ROOT / "main.py",
            ROOT / "ci_cd_deploy.py",
            ROOT / "config/__init__.py",
            ROOT / "pyproject.toml",
            *ROOT.glob("src/**/*.py"),
            *ROOT.glob("tests/**/*.py"),
            *ROOT.glob("scripts/**/*.py"),
            *ROOT.glob("tools/feishu-pi/*.mjs"),
            *ROOT.glob("tools/feishu-pi/package*.json"),
        ]
    ):
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(path.read_bytes())
    return "candidate-" + digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--symbol",
        action="append",
        default=[],
        help="include an additional canonical XBorder symbol",
    )
    args = parser.parse_args()
    os.umask(0o077)
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    from src.core.config_store import ConfigStore
    from src.triggers.facts import monitored_symbols

    config_path = ROOT / "config/config.yaml"
    digest = hashlib.sha256(config_path.read_bytes()).hexdigest()
    config = ConfigStore(config_path).load_raw()
    codes = monitored_symbols(config)
    records = []
    issues = []
    revision = revision_id()
    with tempfile.TemporaryDirectory(prefix="tek-accept-") as tmp:
        dest = Path(tmp)
        numbers, symbols = copy_inputs(ROOT, dest, config)
        symbols = sorted(set(symbols) | set(args.symbol))
        if symbols:
            cache = ROOT / "data/runtime/valuation/cache"
            if cache.is_dir():
                shutil.copytree(cache, dest / "valuation/cache")
        execute(dest, config_path, symbols, records, issues)
    issues.extend(failures(records, codes, numbers, symbols))
    if (
        hashlib.sha256(config_path.read_bytes()).hexdigest() != digest
        or revision_id() != revision
    ):
        issues.append("release/changed")
    folder = ROOT / "data/deployment/acceptance"
    folder.mkdir(parents=True, exist_ok=True)
    when = datetime.now(timezone.utc)
    path = folder / (when.strftime("%Y%m%dT%H%M%S%fZ") + ".json")
    report = {
        "commit": revision,
        "observed_at": when.isoformat(),
        "config_sha256": digest,
        "pool": codes,
        "active_rules": numbers,
        "valuation_symbols": symbols,
        "issues": issues,
        "records": records,
    }
    path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf8",
    )
    print("acceptance evidence", path, "pool", len(codes), "issues", len(issues))
    if issues:
        print("blocked", ", ".join(issues))
        return 1
    print("[TEK_ACCEPTED]", revision)
    return 0


if __name__ == "__main__":
    sys.exit(main())
