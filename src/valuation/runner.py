"""The host selects the executable, package, workspace and entire argument vector."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

import psutil

from . import ADMISSION_SECONDS, Rejected
from .contracts import decode_object, read_receipt
from .identity import fund_product, resolve
from .profiles import digest, validate_profile, verify_capabilities


def check_budget(deadline: float, cancelled: Callable[[], bool]) -> None:
    if time.monotonic() >= deadline:
        raise Rejected("timeout", "calculation")
    if cancelled():
        raise Rejected("cancelled", "calculation")


def _sgx_disclosures(
    symbol: str, deadline: float, cancelled: Callable[[], bool]
) -> str:
    from datetime import date

    from ..data.sgx_disclosures import SGXDisclosureProvider

    provider = SGXDisclosureProvider(deadline=deadline, cancelled=cancelled)
    # CICT's reviewed half-year distribution bridge starts with the April notices.
    end = provider.observed_at.date()
    fund = symbol == "G3B.SI"
    # G3B's January ex-date was announced in November, before the TTM window.
    start = date(2025, 11, 1) if fund else date(2026, 4, 1)
    records = provider.fetch(symbol, start, end)
    fields = ("document_id", "url", "published_at", "title", "type")
    if fund:
        fields = ("document_id", "url", "date", "title", "type")
    return json.dumps(
        {
            "symbol": symbol,
            "retrieved": provider.observed_at.isoformat(),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "rows": [
                {
                    **{key: row[key] for key in fields},
                    "isin": row["security_identity"]["isin_code"],
                }
                for row in records
                # Keep all distributions, plus every notice from the latest
                # verified unit count. Avoid exceeding Windows' env value limit.
                if fund
                or row["date"] >= "2026-11-23"
                or re.search(r"distribution|dividend", row["type"], re.IGNORECASE)
            ],
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _terminate_tree(child: subprocess.Popen) -> None:
    if os.name == "nt":
        try:
            descendants = psutil.Process(child.pid).children(recursive=True)
        except psutil.NoSuchProcess:
            descendants = []
        child.kill()
        for process in reversed(descendants):
            try:
                process.kill()
            except psutil.NoSuchProcess:
                pass
        psutil.wait_procs(descendants, timeout=1)
    else:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    child.wait()


class ExportRunner:
    def __init__(self, python: Path, engine: Path, root: Path):
        self.python, self.root = python, root.resolve()
        self.engine = Path(os.environ.get("TEK_XBORDER_ENGINE") or engine)

    def _verify_installation(self) -> None:
        source = self.engine / "xborder"
        if not (
            self.engine.is_absolute()
            and self.python.is_absolute()
            and self.python.is_file()
            and (source / "__main__.py").is_file()
        ):
            raise Rejected("engine_unavailable", "calculation")

    def check_capabilities(self) -> str:
        return self.capabilities()["model_version"]

    def capabilities(self) -> dict:
        self._verify_installation()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        rc, stdout = self._run(
            ["export-capabilities"], time.monotonic() + ADMISSION_SECONDS, lambda: False
        )
        try:
            if rc or len(stdout.splitlines()) != 1:
                raise ValueError
            caps = decode_object(stdout)
            verify_capabilities(caps)
            return caps
        except (ValueError, RecursionError):
            raise Rejected("profile_unsupported") from None

    def fingerprint(self) -> str:
        """Include packaged models/data, interpreter and installed dependency versions."""
        self._verify_installation()
        source = self.engine / "xborder"
        try:
            digest = hashlib.sha256(self.python.read_bytes())
            files = [*source.rglob("*.py"), self.engine / "requirements.txt"]
            files.extend(
                p
                for p in (self.engine / "data").rglob("*")
                if p.is_file() and "cache" not in p.parts
            )
            for path in sorted(files):
                digest.update(str(path.relative_to(self.engine)).encode())
                digest.update(hashlib.sha256(path.read_bytes()).digest())
            prefix = self.python.parent
            if prefix.name.lower() in ("scripts", "bin"):
                prefix = prefix.parent
            for pattern in ("Lib/site-packages", "lib/python*/site-packages"):
                for meta in sorted(prefix.glob(pattern + "/*.dist-info/METADATA")):
                    digest.update(meta.parent.name.encode())
            return digest.hexdigest()
        except OSError:
            raise Rejected("engine_unavailable", "calculation") from None

    def export(
        self,
        symbol: str,
        snapshot_id: str,
        refresh: bool,
        deadline: float,
        cancelled: Callable[[], bool],
        *,
        profile: dict | None = None,
        profile_version: str | None = None,
    ) -> dict:
        product = fund_product(symbol) or "stock"
        if (
            resolve(symbol, product)["symbol"] != symbol
            or type(refresh) is not bool
            or not re.fullmatch("[0-9a-f]{32}", snapshot_id)
        ):
            raise Rejected("invalid_request", "parse")
        self._verify_installation()
        producer = None
        if profile is not None:
            validate_profile(profile, symbol)
            caps = self.capabilities()
            producer = caps["producer_version"]
            if profile_version is not None and caps["model_version"] != profile_version:
                raise Rejected("profile_mismatch")
        out = self.root / snapshot_id
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.path.lexists(out):
            raise Rejected("output_exists")
        # export_publish creates the previously absent package atomically.
        command = [
            "export",
            symbol,
            "--json",
            str(out / "envelope.json"),
            "--out",
            str(out / "report.md"),
        ]
        if refresh:
            command.append("--refresh")
        if profile is None:
            rc, stdout = self._run(command, deadline, cancelled)
        else:
            # Private sibling, never an input path supplied by the caller or part of the export.
            with TemporaryDirectory(dir=self.root) as directory:
                path = Path(directory) / "profile.json"
                with path.open("x", encoding="utf-8") as stream:
                    json.dump(profile, stream, allow_nan=False)
                rc, stdout = self._run(
                    [*command, "--profile", str(path)], deadline, cancelled
                )
        receipt = read_receipt(
            rc,
            stdout,
            symbol,
            version=producer,
            profile_hash=digest(profile) if profile is not None else None,
        )

        if (
            profile is not None
            and caps.get("capabilities", {}).get("profile_envelope_sha256")
            and not receipt.get("envelope_sha256")
        ):
            raise Rejected("invalid_receipt", "calculation")
        return receipt

    def _run(
        self, args: list[str], deadline: float, cancelled: Callable[[], bool]
    ) -> tuple[int, bytes]:
        command = [str(self.python), "-m", "xborder", *args]
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update(
            PYTHONNOUSERSITE="1",
            PYTHONUTF8="1",
            PYTHONDONTWRITEBYTECODE="1",
            XBORDER_CACHE_DIR=str(self.root / "cache"),
            XBORDER_EVENT_DIR=str(self.root / "events"),
            TMPDIR=str(self.root),
            TMP=str(self.root),
            TEMP=str(self.root),
        )
        if (
            args[0] == "export"
            and args[1].isdigit()
            and fund_product(args[1]) == "reit"
        ):
            from datetime import date

            from ..ah_quotes import tencent_symbol
            from ..data.market_calendar import resolve_market_data_cutoff

            day = resolve_market_data_cutoff(args[1], date.max).effective_end
            env["XBORDER_REIT_SESSION"] = f"{tencent_symbol(args[1])}:{day}"
        if args[0] == "export" and args[1] in ("G3B.SI", "C38U.SI"):
            from ..data.sgx import SGXSource

            try:
                env["XBORDER_SGX_CLOSE"] = json.dumps(
                    SGXSource({}).valuation_close(args[1])
                )
            except Exception as exc:
                raise Rejected(
                    "stale_source",
                    "calculation",
                    "SGX 最新完整交易日的官方收盘价未通过核对。",
                ) from exc
            key = (
                "XBORDER_G3B_EVENTS"
                if args[1] == "G3B.SI"
                else "XBORDER_SGX_DISCLOSURES"
            )
            try:
                env[key] = _sgx_disclosures(args[1], deadline, cancelled)
            except Exception as exc:
                check_budget(deadline, cancelled)
                raise Rejected(
                    "stale_source", "calculation", "SGX 公告目录读取或完整性核对失败。"
                ) from exc
        if (
            len(args) > 1
            and args[0] == "export"
            and (
                args[1].endswith(".HK")
                or args[1] == "BRK-B"
                or re.fullmatch("[A-Z]{1,10}", args[1])
            )
            and not fund_product(args[1])
        ):
            from datetime import date

            from ..data.market_calendar import resolve_market_data_cutoff

            try:
                symbol = args[1]
                listing = resolve(symbol)
                session = resolve_market_data_cutoff(listing["quote_code"], date.max)
                key = f"XBORDER_{listing['market']}_CLOSED_SESSION"
                env[key] = f"{symbol}:{session.effective_end}"
            except ValueError:
                raise Rejected("stale_source", "calculation") from None
        check_budget(deadline, cancelled)
        try:
            child = subprocess.Popen(
                command,
                cwd=self.engine,
                env=env,
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=os.name != "nt",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except OSError:
            raise Rejected("engine_unavailable", "calculation") from None
        with child:
            try:
                while True:
                    check_budget(deadline, cancelled)
                    try:
                        stdout, _ = child.communicate(timeout=0.1)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if child.returncode is None:
                    _terminate_tree(child)
            check_budget(deadline, cancelled)
            return child.returncode, stdout
