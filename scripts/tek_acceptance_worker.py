"""Exercise genuine TEK entrypoints in an isolated, disposable project copy."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from threading import Lock


def symbol(value):
    return str(value).strip().upper().replace(".", "-")


_record_lock = Lock()


def record(kind, **fields):
    with _record_lock:
        print(
            json.dumps({"kind": kind, **fields}, ensure_ascii=False, allow_nan=False),
            flush=True,
        )


def history_window(history, code, observed):
    """Verify the last completed bar even when today's live bar follows it."""
    from zoneinfo import ZoneInfo

    from src.core.report_quotes import ZONES
    from src.data.market_calendar import (
        resolve_market_data_cutoff,
        resolve_market_session,
    )
    from src.instruments.classifier import detect_market

    market_day = observed.astimezone(ZoneInfo(ZONES[detect_market(code)])).date()
    cutoff = resolve_market_data_cutoff(code, market_day, as_of=observed)
    expected = cutoff.effective_end.isoformat()
    days = (
        [str(day)[:10] for day in history["date"]]
        if history is not None and len(history)
        else []
    )
    session = resolve_market_session(code, as_of=observed)
    live = None
    if (
        days
        and session
        and session.open <= observed < session.close
        and days[-1] == market_day.isoformat()
        and days[-1] > expected
    ):
        live = days.pop()
    return {
        "history_rows": len(days),
        "history_end": days[-1] if days else None,
        "expected": expected,
        "intraday_bar": live,
    }


def reports(config):
    from bs4 import BeautifulSoup

    import main
    from src.notification.email_notifier import EmailNotifier
    from src.notification.feishu_notifier import FeishuNotifier
    from src.triggers.facts import LOCAL_ZONE

    class Preview(main.NotifierManager):
        def __init__(self, settings):
            super().__init__(settings)
            self.email = EmailNotifier(settings)
            self.feishu = FeishuNotifier(settings)
            self.telegram = None
            self.cards = []
            self.body = ""
            self.pdf = b""
            self.feishu._post_card = self.card
            self.email._send_email = self.mail

        def card(self, payload):
            self.cards.append(payload["card"])
            return {"status": "sent", "reason": "isolated_render_only"}

        def mail(self, subject, body, pdf_bytes=None):
            self.body = body
            self.pdf = pdf_bytes or b""
            return {"status": "sent", "reason": "isolated_render_only"}

        def _dispatch(self, method, session, *args):
            kind = "daily" if method == "send_daily_report_from_session" else "brief"
            result = super()._dispatch(method, session, *args)
            tables = [
                element["rows"]
                for card in self.cards
                for element in card["body"]["elements"]
                if element["tag"] == "table"
            ]
            rows = [row for table in tables for row in table]
            mail = BeautifulSoup(self.body, "html.parser")
            text = mail.get_text(" ", strip=True)
            visible = ""
            if self.pdf:
                visible = subprocess.run(
                    ["pdftotext", "-layout", "-", "-"],
                    input=self.pdf,
                    capture_output=True,
                    timeout=60,
                    check=True,
                ).stdout.decode("utf8")
            schedule = getattr(session, "dividend_schedule", None) or {}
            quality = session.report_quote_quality["quotes"]
            for raw in session.config["stocks"]:
                code = str(raw)
                ticker = symbol(raw)
                history = session._historical.get(code)
                observed = datetime.now(LOCAL_ZONE)
                q = quality.get(code, {})
                current = session.stocks_data.get(code)
                counts = [
                    x
                    for x in schedule.get("coverage", [])
                    if symbol(x["code"]) == ticker
                ]

                def matches(content, ticker=ticker):
                    return bool(
                        re.search(
                            r"(?<![A-Z0-9])" + re.escape(ticker) + r"(?![A-Z0-9])",
                            symbol(content),
                        )
                    )

                record(
                    "security",
                    report=kind,
                    code=ticker,
                    **history_window(history, code, observed),
                    quote=q.get("quote_status"),
                    source=getattr(current, "quote_source", None),
                    as_of=q.get("quote_as_of"),
                    price=getattr(current, "close", None),
                    missing=q.get("quote_missing_fields"),
                    reason=q.get("quote_reason"),
                    pe=getattr(current, "pe_ratio", None),
                    pb=getattr(current, "pb_ratio", None),
                    price_to_nav=getattr(current, "price_to_nav", None),
                    announcements=len((session.announcements or {}).get(code, [])),
                    dividends={x["source"]: x["status"] for x in counts},
                    email=matches(text),
                    card=sum(matches(" ".join(map(str, row.values()))) for row in rows),
                    pdf=matches(visible) if kind == "daily" else None,
                )
            record(
                "render",
                report=kind,
                card_rows=len(rows),
                cards=len(self.cards),
                html_bytes=len(self.body.encode()),
                pdf_bytes=len(self.pdf),
                pdf_pages=visible.count("\f"),
                pdf_hash=hashlib.sha256(self.pdf).hexdigest() if self.pdf else None,
                email_hash=hashlib.sha256(self.body.encode()).hexdigest(),
                dividend_status=schedule.get("status"),
                dividend_events=len(schedule.get("events", [])),
                channels={
                    k: "captured" if v["status"] == "sent" else v["status"]
                    for k, v in result["deliveries"].items()
                },
                transport="captured",
            )
            return result

    main.NotifierManager = Preview

    def phase(name):
        record("phase", name=name, at=datetime.now(LOCAL_ZONE).isoformat())

    for name, task in [
        ("brief", main.run_brief_report),
        ("daily", main.run_daily_task),
    ]:
        result = task(force=True, config=config, progress=phase)
        ready = result.artifacts.get("data_readiness", {})
        record(
            "report",
            report=name,
            status=result.status,
            reason="render_only" if result.status == "succeeded" else result.reason,
            readiness=ready.get("status"),
            errors=ready.get("error_count"),
            gaps=ready.get("missing_codes"),
            quotes=ready.get("quote_counts"),
            quote_issues=list(ready.get("quote_issues", {})),
            dividend_issues=ready.get("dividend_issues", []),
            announcement_issues=list(ready.get("announcement_issues", {})),
        )


def disclosures(config):
    from concurrent.futures import ThreadPoolExecutor

    from src.data.announcement_fetcher import (
        AnnouncementFetcher,
        announcement_display_window,
    )
    from src.data.content_fetcher import ContentFetcher
    from src.data.us_announcements import SecAnnouncementProvider
    from src.triggers.facts import LOCAL_ZONE, monitored_symbols, normalize_q3_event
    from src.triggers.runtime import TriggerRuntime

    observed = datetime.now(LOCAL_ZONE)
    codes = monitored_symbols(config)
    end, _, start = announcement_display_window(config, observed)
    fetcher = AnnouncementFetcher(config)

    def collect(group, first, *, q3_window=False):
        return fetcher.fetch_announcements_status(
            group,
            first,
            end,
            observed_at=observed,
            deadline=time.monotonic() + TriggerRuntime.SLOW_SECONDS,
            max_pages=32,
            q3_window=q3_window,
        )

    windows = collect(codes, start)
    # Use the production SEC session, issuer checks, clock and reconnect budget.
    sec_codes = [code for code in codes if windows[code]["source"] == "sec"]
    fiscal = collect(sec_codes, start, q3_window=True) if sec_codes else {}
    # An empty directory can prove a quiet period, never a working parser.
    # Look for a real document over the configured dividend history as well.
    older = end - timedelta(days=config["announcements"]["dividend_days"])
    empty = [c for c, v in windows.items() if v["available"] and not v["items"]]
    extended = collect(empty, older) if empty and older < start else {}
    tasks = {}
    for code in codes:
        state = windows[code]
        archive = extended.get(code, state)
        items = sorted(archive["items"], key=lambda item: item["date"], reverse=True)
        source = state["source"]
        chosen = {}
        problems = []
        for item in items:
            try:
                if symbol(item["stock_code"]) != code:
                    raise ValueError("identity_mismatch")
                # SEC fiscal quarters are independently resolved below.
                if source != "sec":
                    normalize_q3_event(item, code, observed_at=observed)
                if code not in extended or not chosen:
                    chosen[item["url"]] = item
            except Exception as exc:  # noqa: BLE001 - preserve per-item failures
                problems.append(type(exc).__name__)
        if source == "sec" and state["available"]:
            try:
                quarter = fiscal[code]
                if not quarter["available"] or quarter["error"]:
                    raise ValueError("fiscal_source_unavailable")
                for item in quarter["items"]:
                    normalize_q3_event(item, code, observed_at=observed)
            except Exception as exc:  # noqa: BLE001 - preserve per-item failures
                problems.append("fiscal_" + type(exc).__name__)
        record(
            "catalog",
            code=code,
            source=source,
            start=str(start),
            end=str(end),
            available=state["available"] and archive["available"],
            count=len(state["items"]),
            selected=len(chosen),
            extended=code in extended,
            problems=problems,
            error=bool(state["error"] or archive["error"]),
        )
        for item in chosen.values():
            tasks.setdefault(source, []).append((code, item))

    def read(group):
        source, work = group
        parser = ContentFetcher(config)
        if source == "sec":
            parser.user_agent = SecAnnouncementProvider(config).provider.sec_user_agent
        for code, item in work:
            url = item["url"]
            try:
                if source == "sgx":
                    fetcher._sgx_provider().detail(item)
                data = parser.fetch_content(url, code, item["date"])
                text = data.get("extracted_text", "").strip()
                sha = data.get("metadata", {}).get("document_sha256")
                valid = bool(
                    data.get("success")
                    and sha
                    and data["metadata"].get("source_complete")
                    and text
                    and re.search(r"[\w]", text)
                    and not re.search(
                        r"access denied|undeclared automated tool|captcha|request rate threshold exceeded",
                        text[:500],
                        re.IGNORECASE,
                    )
                )
                record(
                    "document",
                    code=code,
                    url=url,
                    date=item["date"],
                    valid=valid,
                    sha256=sha,
                    chars=len(text),
                    preview_truncated=data.get("metadata", {}).get("preview_truncated"),
                    source_complete=data.get("metadata", {}).get("source_complete"),
                    cached=data.get("cached"),
                    transport_retries=data.get("metadata", {}).get(
                        "transport_retries", []
                    ),
                    format=data.get("content_type"),
                    error=None
                    if valid
                    else re.sub(
                        r"https?://\S+",
                        "url",
                        str(data.get("error", "empty_or_rejected")),
                    )[:94],
                )
            except Exception as exc:  # noqa: BLE001 - preserve per-item failures
                record(
                    "document",
                    code=code,
                    url=url,
                    date=item["date"],
                    valid=False,
                    error=type(exc).__name__,
                )

    if tasks:
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            list(pool.map(read, tasks.items()))


def rules(config):
    from src.data.market_calendar import resolve_market_session
    from src.triggers import TriggerEvaluator, TriggerStore, collect_dependencies
    from src.triggers.facts import LOCAL_ZONE, load_trigger_facts, monitored_symbols
    from src.triggers.runtime import TriggerRuntime
    from src.triggers.snapshots import load_report_snapshot
    from src.triggers.source_health import DISCLOSURES, source_checks

    def clock():
        return datetime.now(LOCAL_ZONE)

    store = TriggerStore("rules.db")
    active = store.active()
    required = set().union(*(collect_dependencies(r["spec"]) for r in active))
    slow = {p for p in required if not p.startswith("quotes.")} | {DISCLOSURES}
    snapshot = load_trigger_facts(
        slow,
        config,
        as_of=clock(),
        clock=clock,
        session=load_report_snapshot(config),
        budget_seconds=TriggerRuntime.SLOW_SECONDS,
    )
    checks = source_checks(slow, snapshot)
    start = clock()
    prices = load_trigger_facts(
        (required - slow) | {"quotes.*.last"},
        config,
        as_of=start,
        clock=clock,
        budget_seconds=30,
    )
    snapshot.facts.update(prices.facts)
    for c in monitored_symbols(config):
        quote = prices.resolve(f"quotes.{c}.last")
        session = resolve_market_session(c, as_of=start)
        record(
            "facts",
            code=c,
            coverage=snapshot.resolve(f"announcements.{c}.coverage").status,
            quote=quote.status,
            market_open=bool(session and session.is_open(start)),
            as_of=str(quote.as_of) if quote.as_of else None,
        )
    now = clock()
    evaluator = TriggerEvaluator(store)
    initial = evaluator.evaluate(snapshot, now=now)
    observed = evaluator.last_outcomes
    repeated = evaluator.evaluate(snapshot, now=now)
    record(
        "rules",
        active=len(active),
        evaluated=len(observed),
        checks=checks,
        numbers=sorted(t["number"] for t in active),
        outcomes=[
            {"number": o["number"], "truth": o["truth"], "reasons": o["reasons"]}
            for o in observed
        ],
        actions=len(initial),
        duplicates=len(repeated),
    )


def verify_research_pages(ticker: str, pages: list[str]) -> int:
    """Fail acceptance on broken text or machine receipts in the printed report."""
    if not pages:
        raise ValueError("empty_research_pdf")
    for page in pages:
        compact = "".join(page.split())
        if ticker not in compact or "\ufffd" in compact:
            raise ValueError("invalid_research_page")
        if re.search(r'"(?:sha256|refresh_failed|observed_at|claim_token)":', compact):
            raise ValueError("research_receipt_visible")
    return len(pages)


def valuation(config):
    from uuid import uuid4

    from src.core.execution import ExecutionStore
    from src.valuation import TIMEOUT_SECONDS, Rejected, funds, reference
    from src.valuation.artifacts import MARKDOWN_TEMPLATES
    from src.valuation.renderer import render
    from src.valuation.report_view import build_view
    from src.valuation.runner import ExportRunner
    from src.valuation.snapshots import Snapshots, utcnow

    settings = load_settings(sys.argv[2])
    root = Path("valuation").resolve()
    runner = ExportRunner(Path(settings["python"]), Path(settings["engine"]), root)
    snapshots = Snapshots(ExecutionStore(Path("accept-valuation.db")), root)
    fingerprint = runner.fingerprint()

    def cancelled():
        return False

    for ticker in json.loads(Path("valuation.json").read_bytes()):
        stage = "export"
        key = uuid4().hex
        deadline = time.monotonic() + TIMEOUT_SECONDS
        try:
            receipt = runner.export(ticker, key, False, deadline, cancelled)
            stage = "snapshot"
            snapshots.publish("isolated", key, key, fingerprint, receipt, lambda: None)
            inputs = {}
            view = snapshots.by_id(
                "isolated",
                key,
                fingerprint,
                utcnow(),
                report_inputs=inputs,
                original_report=True,
            )
            if (
                not view
                or view["identity"]["symbol"] != ticker
                or not inputs["markdown"].strip()
            ):
                raise ValueError("missing_package")
            if (
                inputs["envelope"]["product"] == "stock"
                and not view.get("reference")
                and not inputs["envelope"]["stock"]["scenarios"].get("base")
            ):
                raise Rejected("not_valued")
            stage = "prepare"
            run = uuid4().hex
            if "fund" in view:
                from src.valuation.research_layout import illustrate_fund

                report = funds.report_view(run, view)
                illustrate_fund(report)
            elif view.get("reference"):
                report = reference.report_view(run, view)
            else:
                report = build_view(run, view, **inputs)
            stage = "render"
            folder = root / run
            folder.mkdir()
            template = report["template_version"]
            pages = 0
            if template in MARKDOWN_TEMPLATES:
                body = inputs["markdown"].encode()
            else:
                report["markdown"] = inputs["markdown"]
                render(report, folder, deadline, cancelled)
                from pypdf import PdfReader

                stage = "verify_pages"
                pdf_path = folder / "report.pdf"
                pages = verify_research_pages(
                    ticker, [page.extract_text() for page in PdfReader(pdf_path).pages]
                )
                body = pdf_path.read_bytes()
            record(
                "valuation",
                code=ticker,
                valid=True,
                fingerprint=fingerprint,
                format="pdf" if body.startswith(b"%PDF-") else "markdown",
                template=template,
                pages=pages,
                as_of=view["quote_as_of"],
                bytes=len(body),
                sha256=hashlib.sha256(body).hexdigest(),
                gaps=view["gaps"],
            )
        except Exception as exc:  # preserve per-item failures
            logging.getLogger(__name__).exception("valuation %s %s", ticker, stage)
            record(
                "valuation",
                code=ticker,
                valid=False,
                stage=stage,
                error=exc.error["code"]
                if isinstance(exc, Rejected)
                else type(exc).__name__,
            )


def load_settings(path):
    from src.core.config_store import ConfigStore

    return ConfigStore(path).load_raw()["interactive"]["feishu"]["assistant"][
        "valuation"
    ]


def run():
    root = Path.cwd().resolve()
    if not (root / ".tek-acceptance").is_file() or (root / ".git").exists():
        raise SystemExit("Isolated copy required")
    os.environ.update(
        SKIP_NOTIFICATIONS="true",
        SKIP_EMAIL="true",
        SKIP_STARTUP_NOTIFICATION="true",
        FEISHU_E2E_SEND="0",
        TRADE_EYES_AUTHORITY_ROOT=str(root / "data/shared_platform"),
    )
    sys.path.insert(0, str(root))
    from src.core.config_store import ConfigStore
    from src.triggers.facts import monitored_symbols

    logging.basicConfig(level=logging.WARNING)
    config = ConfigStore(sys.argv[2]).load_raw()
    config["project_root"] = str(root)
    config["storage"].update(
        cache_dir=str(root / "cache"),
        data_dir=str(root / "data"),
        authority_root=str(root / "data/shared_platform"),
    )
    config.setdefault("point_in_time_data", {})["output_dir"] = str(
        root / "data/point_in_time"
    )
    config["email"] = {"archive_dir": str(root / "data/mail")}
    config["announcements"]["enable_llm_extraction"] = False
    config["interactive"] = {}
    config["llm"] = {}
    config["notification"] = {}
    codes = monitored_symbols(config)
    if not codes or len(codes) != len(config["stocks"]):
        raise ValueError("empty or duplicate universe")
    record("pool", codes=codes)
    {
        "reports": reports,
        "disclosures": disclosures,
        "rules": rules,
        "valuation": valuation,
    }[sys.argv[1]](config)


if __name__ == "__main__":
    try:
        run()
    except Exception as exc:
        record("exception", stage=sys.argv[1], error=type(exc).__name__)
        raise
