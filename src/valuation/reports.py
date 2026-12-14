"""Manual report jobs, one-use display receipts and private delivery outbox."""

from __future__ import annotations

import json
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from jsonschema import Draft202012Validator

from ..core.execution import JobSpec, ModuleDisabled, RunResult
from . import FOREGROUND_SECONDS, TIMEOUT_SECONDS, Rejected, funds, reference
from .artifacts import (
    MARKDOWN_TEMPLATES,
    NATIVE_STOCK,
    Archive,
    attachments,
    encode,
    sha,
)
from .contracts import result
from .identity import fund_product, resolve
from .report_view import build_view
from .runner import check_budget
from .snapshots import utcnow

PARAMETERS = json.loads(Path(__file__).with_name("valuation_report.json").read_bytes())
VALIDATOR = Draft202012Validator(PARAMETERS)
RENDER = "valuation.render"
SEND = "valuation.send"
# Pi/XBorder §2.6 (2026-12-13), starts only after the host displays the proposal.
TTL = timedelta(minutes=15)
# One bounded tool response. Expose continuation so omitted material is explicit.
REPORT_PAGE_CHARS = 6000


def scope_for(chat: str, sender: str) -> str:
    return sha(json.dumps(["feishu", chat, sender]).encode())


def _validate_snapshot(jobs, scope: str, key: str, inputs: dict | None = None) -> dict:
    try:
        snapshot = jobs.snapshots.by_id(
            scope, key, jobs.runner.fingerprint(), utcnow(),
            report_inputs=inputs, original_report=True,
        )
    except Rejected:
        snapshot = None
    if not snapshot:
        raise Rejected("snapshot_invalid")
    return snapshot


class Reports:
    def __init__(self, jobs, transport, allowed):
        self.jobs, self.store, self.runtime = jobs, jobs.store, jobs.runtime
        self.archive = Archive(self.store, jobs.runner.root)
        self.transport, self.allowed = transport, allowed

    def specs(self) -> tuple:
        return (
            JobSpec(
                RENDER, self._render, lane="valuation", timeout_seconds=TIMEOUT_SECONDS
            ),
            JobSpec(SEND, self._deliver, lane="valuation_delivery"),
        )

    def _render(self, payload, context) -> RunResult:
        start = time.monotonic()
        deadline = start + TIMEOUT_SECONDS

        def check():
            check_budget(deadline, context.cancel_event.is_set)

        scope = payload["scope"]
        try:
            self.archive.cleanup()
            context.progress("validation")
            inputs = {}
            snapshot = _validate_snapshot(
                self.jobs, scope, payload["snapshot_id"], inputs
            )
            check()
            fetched = time.monotonic()
            context.progress("render")
            root = self.archive.root
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if root.resolve() != root.absolute():
                raise Rejected("render_failed", "render")
            with tempfile.TemporaryDirectory(dir=root) as temp:
                folder = Path(temp)
                if "fund" in snapshot:
                    view = funds.report_view(context.run_id, snapshot)
                    if payload.get("illustrated"):
                        from .research_layout import illustrate_fund

                        illustrate_fund(view)
                elif snapshot.get("reference"):
                    view = reference.report_view(context.run_id, snapshot)
                else:
                    view = build_view(context.run_id, snapshot, **inputs)
                    if payload.get("original"):
                        view["template_version"] = NATIVE_STOCK
                        view["summary"] = "XBorder 原版 Markdown\n" + view["summary"]
                if view["template_version"] in MARKDOWN_TEMPLATES:
                    (folder / "report.md").write_bytes(inputs["markdown"].encode())
                else:
                    from .renderer import render

                    view["markdown"] = inputs["markdown"]
                    render(view, folder, deadline, context.cancel_event.is_set)
                view.pop("markdown", None)
                timing = {
                    "input_seconds": fetched - start,
                    "render_seconds": time.monotonic() - fetched,
                }
                self.archive.publish(folder, view, scope, timing, check)
            return RunResult(artifacts={"report_id": context.run_id})
        except Rejected as exc:
            return RunResult("failed", str(exc))
        except Exception as exc:  # noqa: BLE001 - isolate renderer and transport failures
            return RunResult(
                "failed", "render_failed", {"diagnostic": type(exc).__name__}
            )

    def _authorize(self, chat, sender, message):
        if (
            not all(isinstance(v, str) and v.strip() for v in (chat, sender, message))
            or not self.allowed(chat)
            or not self.runtime.module_status("valuation")["enabled"]
        ):
            raise Rejected("denied", "permission")
        return scope_for(chat, sender)

    def query(
        self,
        chat: str,
        sender: str,
        message: str,
        args: dict,
        request: str,
        *,
        digest: str | None = None,
    ) -> dict:
        scope = self._authorize(chat, sender, message)
        if not VALIDATOR.is_valid(args):
            raise Rejected("invalid_request", "parse")
        op = args["op"]
        if op == "read":
            inputs = {}
            snapshot = _validate_snapshot(self.jobs, scope, args["snapshot_id"], inputs)
            text = inputs["markdown"]
            start = args.get("offset", 0)
            if type(start) is not int or not 0 <= start < len(text):
                raise Rejected("invalid_request", "parse")
            end = min(start + REPORT_PAGE_CHARS, len(text))
            headings = []
            cursor = 0
            for line in text.splitlines(keepends=True):
                if line.startswith(("## ", "### ")) and len(headings) < 48:
                    headings.append({"offset": cursor, "heading": line.strip()[:120]})
                cursor += len(line)
            return result(
                request,
                "ready",
                {
                    "snapshot_id": args["snapshot_id"],
                    "identity": snapshot["identity"],
                    "quote_as_of": snapshot["quote_as_of"],
                    "producer_version": snapshot["producer_version"],
                    "currency": snapshot["currency"],
                    "gaps": snapshot["gaps"],
                    "report_sha256": sha(text.encode()),
                    "offset": start,
                    "next_offset": end if end < len(text) else None,
                    "total_chars": len(text),
                    "sections": headings,
                    "markdown": text[start:end],
                },
                warnings=snapshot["warnings"],
            )
        if op == "confirm_send":
            if not digest or sha(args["confirmation_token"].encode()) != digest:
                raise Rejected("confirmation_required", "permission")
            return self.confirm(chat, sender, message, digest, request)
        if op == "find":
            self.archive.cleanup()
            symbol = args["symbol"]
            reports = self.archive.find(
                scope, resolve(symbol, fund_product(symbol) or "stock")["symbol"]
            )
            return result(request, "ready", {"reports": reports})
        html = args.get("include_html", False)
        if op == "resend_preview":
            self.archive.cleanup()
            return self.preview(scope, message, args["report_id"], html, op, request)
        payload = {
            "scope": scope,
            "message": message,
            "snapshot_id": args["snapshot_id"],
            "include_html": html,
            "original": args.get("original", False),
            "illustrated": args.get("illustrated", False),
        }
        try:
            run = self.runtime.submit(
                RENDER, payload, source="feishu", request_id=sha(encode(payload))
            )
        except ModuleDisabled:
            raise Rejected("denied", "permission") from None
        return self.status(scope, message, run, request, wait=True)

    def status(
        self,
        scope: str,
        message: str,
        run: str,
        request: str,
        *,
        wait=False,
        cancel=False,
    ) -> dict:
        row = self.store.get(run)
        if (
            not row
            or row["job_id"] not in (RENDER, SEND)
            or row["payload"]["scope"] != scope
        ):
            raise Rejected("job_not_found", "permission")
        sending = row["job_id"] == SEND
        if cancel and sending:
            raise Rejected("not_cancellable", "permission")
        if cancel and row["status"] in ("running", "queued"):
            self.runtime.cancel(run)
            row = self.store.get(run)
        if wait and self.runtime.running:
            try:
                row = self.runtime.wait(run, timeout=FOREGROUND_SECONDS)
            except TimeoutError:
                row = self.store.get(run)
        if row["status"] in ("queued", "running"):
            submitted = datetime.fromtimestamp(row["created"], timezone.utc)
            data = {
                "stage": row["stage"] or row["status"],
                "submitted_at": submitted.isoformat(),
                "elapsed_seconds": max(0, time.time() - row["created"]),
                "completed_symbols": 0,
                "total_symbols": 1,
            }
            if sending:
                data.update(run_id=run, receipts=self.receipts(run))
            return result(request, row["status"], data, job_id=run)
        if sending:
            receipts = self.receipts(run)
            states = {r["status"] for r in receipts}
            if row["status"] == "unknown" or "delivery_unknown" in states:
                state = "delivery_unknown"
            elif states == {"delivered"} and row["status"] == "succeeded":
                state = "delivered"
            else:
                state = "partial" if "delivered" in states else "failed"
            code = (
                row["reason"]
                if row["reason"] in {"artifact_missing", "denied"}
                else "delivery_failed"
            )
            error = (
                None
                if state == "delivered"
                else Rejected(
                    "delivery_unknown" if state == "delivery_unknown" else code,
                    "delivery",
                ).error
            )
            return result(
                request, state, {"run_id": run, "receipts": receipts}, error, job_id=run
            )
        if row["status"] != "succeeded":
            reason = row["reason"]
            if reason == "cancelled":
                return result(request, "cancelled", {}, job_id=run)
            code = (
                reason if reason in ("timeout", "snapshot_invalid") else "render_failed"
            )
            exc = Rejected(
                code, "validation" if code == "snapshot_invalid" else "render"
            )
            return result(
                request,
                exc.state,
                {"snapshot_id": row["payload"]["snapshot_id"]},
                exc.error,
                job_id=run,
            )
        return self.preview(
            scope, message, run, row["payload"]["include_html"], "prepare", request
        )

    def preview(self, scope, message, key, html, action, request) -> dict:
        manifest, _, checksum = self.archive.read(scope, key)
        if manifest["template_version"] in MARKDOWN_TEMPLATES:
            html = False
        token = "vr_" + uuid4().hex
        with self.store.connection() as db:
            db.execute(
                "INSERT INTO valuation_report_tokens(digest,scope,message,report,manifest_sha,html,action) VALUES(?,?,?,?,?,?,?)",
                (sha(token.encode()), scope, message, key, checksum, html, action),
            )
        data = {
            **{
                k: manifest[k]
                for k in ("reference", "quality", "product", "trigger_supported")
                if k in manifest
            },
            "report_id": key,
            "snapshot_id": manifest["snapshot_id"],
            "date": manifest["date"],
            "created_at": manifest["created_at"],
            "attachments": attachments(manifest, html),
            "include_html": html,
            "audience": ["原授权飞书会话"],
            "preview": manifest["summary"],
            "thumbnail": {
                k: v
                for k, v in manifest["files"].get("preview.png", {}).items()
                if k != "scope"
            }
            or None,
            "confirmation_token": token,
            "expires_at": (utcnow() + TTL).isoformat(),
            "action": action,
            "timing": manifest["timing"],
        }
        return result(
            request,
            "requires_confirmation",
            data,
            job_id=key if action == "prepare" else None,
        )

    def activate(self, chat, sender, message, token) -> bool:
        scope = self._authorize(chat, sender, message)
        with self.store.connection() as db:
            return bool(
                db.execute(
                    "UPDATE valuation_report_tokens SET expires=? WHERE scope=? AND message=? AND digest=? AND expires IS NULL",
                    ((utcnow() + TTL).isoformat(), scope, message, sha(token.encode())),
                ).rowcount
            )

    def confirm(self, chat, sender, message, digest, request) -> dict:
        scope = self._authorize(chat, sender, message)
        with self.store.connection() as db:
            row = db.execute(
                "SELECT * FROM valuation_report_tokens WHERE scope=? AND digest=?",
                (scope, digest),
            ).fetchone()
        if not row or message == row["message"] or not row["expires"]:
            raise Rejected("denied", "permission")
        if row["run"]:
            return self.status(scope, message, row["run"], request)
        if utcnow() >= datetime.fromisoformat(row["expires"]):
            return result(
                request,
                "expired",
                {},
                Rejected("confirmation_expired", "permission").error,
            )
        manifest, _, _ = self.archive.read(scope, row["report"], row["manifest_sha"])
        if row["action"] == "prepare":
            _validate_snapshot(self.jobs, scope, manifest["snapshot_id"])
        payload = {
            "scope": scope,
            "chat": chat,
            "sender": sender,
            "message": message,
            "report": row["report"],
            "manifest_sha": row["manifest_sha"],
            "html": bool(row["html"]),
            "action": row["action"],
        }
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT * FROM valuation_report_tokens WHERE scope=? AND digest=?",
                (scope, digest),
            ).fetchone()
            run = current["run"]
            if not run:
                if (
                    tuple(row) != tuple(current)
                    or db.execute(
                        "SELECT 1 FROM valuation_report_tokens WHERE scope=? AND confirmed=?",
                        (scope, message),
                    ).fetchone()
                ):
                    raise Rejected("denied", "permission")
                if utcnow() >= datetime.fromisoformat(row["expires"]):
                    return result(
                        request,
                        "expired",
                        {},
                        Rejected("confirmation_expired", "permission").error,
                    )
                run = self.store.submit(
                    SEND, payload, request_id=digest, db=db, source="feishu"
                )
                db.execute(
                    "UPDATE valuation_report_tokens SET confirmed=?,run=? WHERE digest=?",
                    (message, run, digest),
                )
        self.runtime.wake()
        return self.status(scope, message, run, request, wait=True)

    def receipts(self, run: str) -> list:
        with self.store.connection() as db:
            return [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT receipt FROM valuation_report_receipts WHERE run=? ORDER BY rowid",
                    (run,),
                )
            ]

    def _deliver(self, payload, context) -> RunResult:
        chat = payload["chat"]
        try:
            with self.store.connection() as db:
                binding = db.execute(
                    "SELECT * FROM valuation_report_tokens WHERE run=?",
                    (context.run_id,),
                ).fetchone()
            if (
                not binding
                or any(
                    binding[k] != payload[k]
                    for k in ("scope", "action", "report", "html", "manifest_sha")
                )
                or binding["confirmed"] != payload["message"]
            ):
                raise Rejected("denied")
            scope = self._authorize(chat, payload["sender"], payload["message"])
            if scope != payload["scope"]:
                raise Rejected("denied")
            manifest, files, _ = self.archive.read(
                scope, payload["report"], payload["manifest_sha"]
            )
        except Rejected as exc:
            return RunResult("failed", str(exc))
        summary = (
            ("历史重发 · " if payload["action"] == "resend_preview" else "")
            + manifest["summary"]
        )
        parts = {
            "summary": summary,
            **{
                a["name"]: files[a["name"]]
                for a in attachments(manifest, payload["html"])
            },
        }
        if not context.mark_side_effect("delivery"):
            return RunResult("failed", "cancelled")
        for name, body in parts.items():

            def record(part=name, **values):
                entry = dict(
                    channel="feishu", part=part, at=utcnow().isoformat(), **values
                )
                with self.store.connection() as db:
                    db.execute(
                        "INSERT INTO valuation_report_receipts VALUES(?,?,?) ON CONFLICT(run,part) DO UPDATE SET receipt=excluded.receipt",
                        (context.run_id, part, json.dumps(entry)),
                    )

            if (
                context.cancel_event.is_set()
                or not self.allowed(chat)
                or not self.transport
            ):
                record(status="failed", reason="delivery_disabled")
                continue
            record(status="delivery_unknown", reason="pending")
            try:
                receipt = self.transport(chat, name, body, record)
                record(**receipt)
            except Exception as exc:  # noqa: BLE001 - isolate renderer and transport failures
                record(status="delivery_unknown", reason=type(exc).__name__)
        states = {r["status"] for r in self.receipts(context.run_id)}
        return RunResult(
            "succeeded"
            if states == {"delivered"}
            else "partial"
            if "delivered" in states
            else "failed"
        )
