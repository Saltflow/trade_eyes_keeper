"""The host selects the executable, package, workspace and entire argument vector."""

from __future__ import annotations

import hashlib
import os
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Callable

import psutil

from . import VERSION, Rejected
from .contracts import read_receipt
from .identity import resolve


def check_budget(deadline: float, cancelled: Callable[[], bool]) -> None:
    if time.monotonic() >= deadline:
        raise Rejected("timeout", "calculation")
    if cancelled():
        raise Rejected("cancelled", "calculation")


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
        self.python, self.engine, self.root = python, engine, root.resolve()

    def _verify_installation(self) -> Path:
        source = self.engine / "xborder"
        if not (
            self.engine.is_absolute()
            and self.python.is_absolute()
            and self.python.is_file()
            and (source / "__main__.py").is_file()
        ):
            raise Rejected("engine_unavailable", "calculation")
        try:
            version = (source / "__init__.py").read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise Rejected("engine_unavailable", "calculation") from None
        if not re.search(
            rf'^__version__\s*=\s*["\']{re.escape(VERSION)}["\']\s*$',
            version,
            re.MULTILINE,
        ):
            raise Rejected("version_mismatch")
        return source

    def fingerprint(self) -> str:
        """Include packaged models/data, interpreter and installed dependency versions."""
        source = self._verify_installation()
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
            return VERSION + ":" + digest.hexdigest()
        except OSError:
            raise Rejected("engine_unavailable", "calculation") from None

    def export(
        self,
        symbol: str,
        snapshot_id: str,
        refresh: bool,
        deadline: float,
        cancelled: Callable[[], bool],
    ) -> dict:
        if (
            resolve(symbol)["symbol"] != symbol
            or type(refresh) is not bool
            or not re.fullmatch("[0-9a-f]{32}", snapshot_id)
        ):
            raise Rejected("invalid_request", "parse")
        self._verify_installation()
        out = self.root / snapshot_id
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.path.lexists(out):
            raise Rejected("output_exists")
        # export_publish creates the previously absent package atomically.
        command = [
            str(self.python),
            "-m",
            "xborder",
            "export",
            symbol,
            "--json",
            str(out / "envelope.json"),
            "--out",
            str(out / "report.md"),
        ]
        if refresh:
            command.append("--refresh")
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
            return read_receipt(child.returncode, stdout, symbol)
