"""Immutable, scope-bound report archives. No filenames supplied by the model."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path

from . import Rejected, funds, reference
from .contracts import ARTIFACTS
from .snapshots import utcnow

# Manual archive policy, Pi/XBorder §4.2, 2026-12-13. P2 evidence is independent.
RETENTION = timedelta(days=90)
NATIVE_STOCK = "xborder.stock.markdown/1"
MARKDOWN_TEMPLATES = (reference.SCHEMA, funds.TEMPLATE, NATIVE_STOCK)
FILES = {
    "report.md",
    "report.html",
    "report.pdf",
    "preview.png",
    "view.json",
    "scenario.png",
    "hurdles.png",
    "bridge.png",
    "peers.png",
    "returns.png",
    "sensitivity.png",
}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encode(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()


def _directory(root: Path, key: str) -> Path:
    path = root / key
    if not re.fullmatch("[0-9a-f]{32}", key) or path.resolve() != path.absolute():
        raise Rejected("artifact_missing")
    return path


def attachments(manifest: dict, include_html: bool) -> list:
    images = [k for k in ("scenario.png", "hurdles.png") if k in manifest["files"]]
    markdown = manifest.get("template_version") in MARKDOWN_TEMPLATES
    names = ["report.md"] if markdown else [*images, "report.pdf"]
    if include_html and not markdown:
        names.append("report.html")
    return [
        {k: v for k, v in manifest["files"][name].items() if k != "scope"}
        for name in names
    ]


class Archive:
    def __init__(self, store, root: Path):
        self.store, self.root = store, root / "reports"
        with store.connection() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS valuation_reports(
              id TEXT PRIMARY KEY, scope TEXT NOT NULL, symbol TEXT NOT NULL,
              snapshot TEXT NOT NULL, created TEXT NOT NULL, expires TEXT NOT NULL,
              manifest_sha TEXT NOT NULL, quote_date TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS valuation_report_history ON
              valuation_reports(scope,symbol,created DESC);
            CREATE TABLE IF NOT EXISTS valuation_report_tokens(
              digest TEXT PRIMARY KEY, scope TEXT NOT NULL, message TEXT NOT NULL,
              report TEXT NOT NULL, manifest_sha TEXT NOT NULL, html INTEGER NOT NULL,
              action TEXT NOT NULL, expires TEXT, confirmed TEXT, run TEXT UNIQUE,
              UNIQUE(scope,confirmed));
            CREATE TABLE IF NOT EXISTS valuation_report_receipts(
              run TEXT, part TEXT, receipt TEXT NOT NULL, PRIMARY KEY(run,part));
            """)

    def publish(
        self, folder: Path, view: dict, scope: str, timing: dict, check
    ) -> None:
        key = view["report_id"]
        dest = _directory(self.root, key)
        created = utcnow()
        expires = created + RETENTION
        metadata = {
            "scope": scope,
            "created_at": created.isoformat(),
            "expires_at": expires.isoformat(),
        }
        files = {}
        for path in sorted(folder.iterdir()):
            if path.name not in FILES or path.is_symlink():
                raise Rejected("render_failed", "render")
            data = path.read_bytes()
            files[path.name] = dict(
                name=path.name,
                type=path.suffix[1:],
                size=len(data),
                sha256=sha(data),
                **metadata,
            )
        if view["template_version"] in MARKDOWN_TEMPLATES:
            if set(files) != {"report.md"}:
                raise Rejected("render_failed", "render")
            if (
                "fund" in view
                and files["report.md"]["sha256"]
                != view["fund"]["artifacts"]["markdown"]["sha256"]
            ):
                raise Rejected("hash_mismatch", "render")
        elif not {"report.pdf", "report.html"} <= files.keys() or "report.md" in files:
            raise Rejected("render_failed", "render")
        view["artifacts"] = list(files.values())
        (folder / "view.json").write_bytes(encode(view))
        data = (folder / "view.json").read_bytes()
        files["view.json"] = dict(
            name="view.json", type="json", size=len(data), sha256=sha(data), **metadata
        )
        manifest = dict(
            **{
                k: view[k]
                for k in ("reference", "quality", "product", "trigger_supported")
                if k in view
                and ("fund" in view or view["template_version"] in MARKDOWN_TEMPLATES)
            },
            report_id=key,
            snapshot_id=view["snapshot_id"],
            symbol=view["identity"]["symbol"],
            date=view["as_of"],
            template_version=view["template_version"],
            summary=view["summary"],
            files=files,
            timing=timing,
            **metadata,
        )
        raw = encode(manifest)
        (folder / "manifest.json").write_bytes(raw)
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            check()
            db.execute(
                "INSERT INTO valuation_reports VALUES(?,?,?,?,?,?,?,?)",
                (
                    key,
                    scope,
                    manifest["symbol"],
                    manifest["snapshot_id"],
                    metadata["created_at"],
                    metadata["expires_at"],
                    sha(raw),
                    manifest["date"],
                ),
            )
            folder.rename(dest)

    def read(
        self, scope: str, key: str, expected: str | None = None
    ) -> tuple[dict, dict, str]:
        with self.store.connection() as db:
            row = db.execute(
                "SELECT * FROM valuation_reports WHERE scope=? AND id=?", (scope, key)
            ).fetchone()
        if not row or utcnow() >= datetime.fromisoformat(row["expires"]):
            raise Rejected("artifact_missing", "archive")
        try:
            folder = _directory(self.root, key)

            def read_file(name):
                path = folder / name
                if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
                    raise Rejected("artifact_missing", "archive")
                return path.read_bytes()

            raw = read_file("manifest.json")
            if sha(raw) != row["manifest_sha"] or (expected and expected != sha(raw)):
                raise Rejected("artifact_missing", "archive")
            manifest = json.loads(raw)
            contents = {}
            for name, info in manifest["files"].items():
                if name not in FILES:
                    raise Rejected("artifact_missing", "archive")
                data = read_file(name)
                if sha(data) != info["sha256"] or len(data) != info["size"]:
                    raise Rejected("artifact_missing", "archive")
                contents[name] = data
            return manifest, contents, sha(raw)
        except OSError:
            raise Rejected("artifact_missing", "archive") from None

    def find(self, scope: str, symbol: str) -> list:
        with self.store.connection() as db:
            rows = db.execute(
                "SELECT * FROM valuation_reports WHERE scope=? AND symbol=? ORDER BY created DESC",
                (scope, symbol),
            ).fetchall()
        reports = []
        for row in rows:
            try:
                self.read(scope, row["id"])
                available = True
            except Rejected:
                available = False
            reports.append(
                {
                    "report_id": row["id"],
                    "symbol": symbol,
                    "date": row["quote_date"],
                    "created_at": row["created"],
                    "expires_at": row["expires"],
                    "available": available,
                }
            )
        return reports

    def cleanup(self) -> None:
        """Collect only known, expired directories. Keep receipts and pinned evidence."""
        now = utcnow()
        with self.store.connection() as db:
            reports = db.execute(
                "SELECT id FROM valuation_reports WHERE expires<=?", (now.isoformat(),)
            ).fetchall()
            snapshots = db.execute(
                "SELECT id FROM valuation_snapshots WHERE published_at<=?",
                ((now - RETENTION).isoformat(),),
            ).fetchall()
            tables = {
                r[0]
                for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            for row in snapshots:
                key = row[0]
                if any(
                    table in tables
                    and db.execute(
                        f"SELECT 1 FROM {table} WHERE instr({column},?) LIMIT 1", (key,)
                    ).fetchone()
                    for table, column in (
                        ("valuation_lines", "rule"),
                        ("valuation_proposals", "body"),
                        ("trigger_occurrences", "context"),
                    )
                ):
                    continue
                self._remove(self.root.parent, key, set(ARTIFACTS.values()))
        for row in reports:
            self._remove(self.root, row[0], FILES | {"manifest.json"})

    @staticmethod
    def _remove(root: Path, key: str, allowed: set) -> None:
        try:
            path = _directory(root, key)
        except (Rejected, OSError):
            return
        if path.is_dir() and all(
            p.name in allowed and p.is_file() and not p.is_symlink()
            for p in path.iterdir()
        ):
            shutil.rmtree(path, ignore_errors=True)
