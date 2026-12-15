"""Private opt-in periodic filing checks on TEK's existing executor."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from zoneinfo import ZoneInfo

from ..core.execution import TERMINAL, JobSpec, ModuleSpec, RunResult
from .filings import disclosures, newer_than_subscription
from .identity import resolve
from .reports import scope_for
from .watch_topics import (
    MAJOR,
    REPORT,
    VALUE,
    change_summary,
    disclosure_kind,
    latest_point,
    normalize_topics,
    price_change,
)

logger = logging.getLogger(__name__)
MODULE = "filing_watch"
POLL = "filing_watch.poll"
SH = ZoneInfo("Asia/Shanghai")
# Operating policy, not valuation assumptions. Cap source fan-out and message
# volume. The private confirmation states the limits before enrolling.
INTERVAL = 3600
MAX_WATCHES = 5
DAILY_CAP = 3
CONFIRM_SECONDS = 900
FOLLOWUP = 30
LIFETIME = 30 * 86400
SCHEMA = """
CREATE TABLE IF NOT EXISTS filing_watch (
    scope TEXT, symbol TEXT, chat TEXT NOT NULL, generation TEXT UNIQUE,
    started REAL NOT NULL, next_at REAL NOT NULL, checked REAL,
    state TEXT NOT NULL, PRIMARY KEY(scope,symbol));
CREATE TABLE IF NOT EXISTS filing_consent (
    scope TEXT PRIMARY KEY,symbol TEXT,digest TEXT,expires REAL);
CREATE TABLE IF NOT EXISTS filing_events (
    scope TEXT, symbol TEXT, generation TEXT, fingerprint TEXT,
    day TEXT, kind TEXT, created REAL, state TEXT, job TEXT, receipt TEXT,
    PRIMARY KEY(scope,fingerprint));
CREATE TABLE IF NOT EXISTS filing_changes (
    generation TEXT, fingerprint TEXT, previous TEXT, snapshot TEXT,
    PRIMARY KEY(generation,fingerprint));
CREATE INDEX IF NOT EXISTS filing_progress ON filing_events(generation,state);
CREATE INDEX IF NOT EXISTS filing_budget ON filing_events(scope,created);
"""


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def route_authorized(app, chat: str) -> bool:
    """A wildcard for interactive access cannot grant background research."""
    if not app.enabled or not app.gate.is_allowed(chat):
        return False
    if chat in app.allowed_chat_ids:
        return True
    path = Path(app.execution_runtime.store.path).with_name("filing_watch_chats.sha256")
    try:
        return _digest(chat) in path.read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError):
        return False


def _in_pool(config: dict, symbol: str) -> bool:
    for raw in config.get("stocks", []):
        try:
            code = (
                raw.get("code", raw.get("stock_code")) if isinstance(raw, dict) else raw
            )
            if resolve(str(code))["symbol"] == symbol:
                return True
        except ValueError:
            continue
    return False


def _summary(event: dict, reply: dict) -> str:
    symbol = event["symbol"]
    lines = [f"{symbol} · {event['day']} 披露{event['kind']}"]
    item = next(iter(reply.get("data", {}).get("items", [])), {})
    if (
        reply["state"] in ("ready", "partial")
        and item.get("snapshot_id")
        and item.get("identity", {}).get("symbol") == symbol
    ):
        lines.append(
            f"XBorder 已重新计算，报价日期 {item.get('quote_as_of') or '未知'}。"
        )
        if item.get("reference"):
            lines.append("仅供参考，不代表完整内在价值。")
        elif item.get("state") == "ready" and not item.get("gaps"):
            prices = (
                item.get("scenarios", {}).get("base", {}).get("hurdle_prices_quote", {})
            )
            values = [
                f"{float(k):.1%} 对应 {v:,.2f}"
                for k, v in prices.items()
                if type(v) in (int, float)
            ]
            if values:
                lines.append(
                    f"基准情景（{item['identity']['currency']}/股）　"
                    + " · ".join(values)
                )
        else:
            lines.append("数据有缺口，请先查阅模型限制。")
        lines.append(
            "新公告触发了计算，数据源可能尚未纳入本期财报。"
            if event["kind"] in ("年报", "半年报", "季报")
            else "新公告触发了计算，数据源可能尚未纳入该事项。"
        )
        lines.append(f"可回复「读取 {symbol} 原版报告并说明数据时点」。")
    elif (item.get("error") or {}).get("code") == "stale_source":
        lines.append(
            "报价日期或研究资料未通过时效检查，未引用旧估值。"
            "盘中报价不能替代最近收盘价。请在收盘数据更新后再查，必要时手动同步。"
        )
    elif item.get("state") == "unvalued":
        lines.append("本次资料不足以支持估值。请先查看原版报告中的模型限制。")
    else:
        lines.append("本次未取得可用估值，未引用旧结果。可核对数据源或手动同步后再查。")
    return "\n".join(lines)


class ResearchWatch:
    def __init__(
        self,
        execution,
        jobs,
        config_provider,
        allowed,
        send,
        fetcher_factory=None,
        clock=None,
    ):
        self.execution = execution
        self.store = execution.store
        self.jobs = jobs
        self.config = config_provider
        self.allowed = allowed
        self.send = send
        self.fetcher_factory = fetcher_factory
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.lock = threading.RLock()
        self.dispatch_lock = threading.RLock()
        self.recovered = False
        self.started = False
        self.pending = None
        with self.store.connection() as db:
            db.executescript(SCHEMA)
            # Prior consents and subscriptions authorize periodic reports only.
            db.execute("BEGIN IMMEDIATE")
            for table in ("filing_consent", "filing_watch"):
                columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
                if "topics" not in columns:
                    db.execute(
                        f"ALTER TABLE {table} ADD COLUMN topics TEXT NOT NULL DEFAULT '财报'"
                    )
                if table == "filing_watch" and "last_value" not in columns:
                    db.execute("ALTER TABLE filing_watch ADD COLUMN last_value TEXT")
        execution.register(
            ModuleSpec(
                MODULE,
                (
                    JobSpec(
                        POLL,
                        self._poll,
                        lane=MODULE,
                        concurrency_key=POLL,
                        timeout_seconds=120,
                    ),
                ),
            )
        )
        execution.bind_lifecycle(MODULE, self.lifecycle)

    def start(self):
        if self.execution.module_status(MODULE)["enabled"]:
            self.lifecycle(True)

    def lifecycle(self, on: bool):
        with self.lock:
            self.started = on
            self.execution.cancel_timer(POLL)
            if on:
                # A crashed worker may already have sent a message. Never resend.
                if not self.recovered:
                    with self.store.connection() as db:
                        db.execute(
                            "UPDATE filing_events SET state='unknown' WHERE state='sending'"
                        )
                        self._expire(db, self.clock().timestamp())
                    self.recovered = True
                self.arm()

    @staticmethod
    def _stop_jobs(db, gen):
        db.execute("DELETE FROM filing_changes WHERE generation=?", (gen,))
        db.execute(
            """UPDATE valuation_jobs SET cancelled=1 WHERE id IN
            (SELECT job FROM filing_events WHERE generation=? AND state='running')""",
            (gen,),
        )
        db.execute(
            """UPDATE filing_events SET state='stopped' WHERE generation=?
            AND state IN ('running','reserved')""",
            (gen,),
        )

    def _expire(self, db, now):
        for row in db.execute(
            "SELECT generation FROM filing_watch WHERE started<=?", (now - LIFETIME,)
        ).fetchall():
            self._stop_jobs(db, row[0])
        db.execute("DELETE FROM filing_watch WHERE started<=?", (now - LIFETIME,))
        db.execute("DELETE FROM filing_consent WHERE expires<=?", (now,))

    def arm(self):
        with self.lock:
            if not self.started:
                return
            now = self.clock().timestamp()
            with self.store.connection() as db:
                due = db.execute(
                    """SELECT min(next_at) FROM filing_watch WHERE started>?""",
                    (now - LIFETIME,),
                ).fetchone()[0]
                pending = db.execute(
                    """SELECT 1 FROM filing_events e JOIN filing_watch w USING(generation)
                    WHERE e.state IN ('reserved','running') AND w.started>? LIMIT 1""",
                    (now - LIFETIME,),
                ).fetchone()
            if pending:
                due = min(due, now + FOLLOWUP)
            if due is not None:
                self.execution.add_timer(
                    POLL, max(now + 1, due), self.tick, module_id=MODULE
                )
            else:
                self.execution.cancel_timer(POLL)

    def tick(self):
        with self.lock:
            if not self.started:
                return
            try:
                last = self.execution.store.get(self.pending) if self.pending else None
                if not last or last["status"] in TERMINAL:
                    self.pending = self.execution.submit(POLL, {}, source=MODULE)
            finally:
                # Recheck after dispatch in case the process stopped before re-arming.
                self.execution.add_timer(
                    POLL,
                    self.clock() + timedelta(seconds=FOLLOWUP),
                    self.arm,
                    module_id=MODULE,
                )

    def health(self):
        with self.store.connection() as db:
            cutoff = self.clock().timestamp() - LIFETIME
            n, gaps, waiting = db.execute(
                """SELECT count(*),count(*) FILTER (WHERE state IN ('gap','both_gap')),
                   count(*) FILTER (WHERE state IN ('value_gap','both_gap'))
                   FROM filing_watch WHERE started>?""",
                (cutoff,),
            ).fetchone()
            unresolved = db.execute(
                """SELECT count(*) FROM filing_events e JOIN filing_watch w USING(generation)
                WHERE w.started>? AND e.state IN ('failed','error','unknown')""",
                (cutoff,),
            ).fetchone()[0]
        return {
            "started": self.started,
            "subscriptions": n,
            "source_gaps": gaps,
            "waiting_for_value": waiting,
            "unresolved": unresolved,
        }

    def propose(self, chat, owner, symbol, topics=REPORT):
        topics = normalize_topics(topics)
        symbol = resolve(symbol)["symbol"]
        if (
            not self.started
            or not self.allowed(chat)
            or not _in_pool(self.config(), symbol)
        ):
            raise ValueError("subscription_unavailable")
        token = "vs_" + secrets.token_hex(16)
        with self.store.connection() as db:
            db.execute(
                "INSERT OR REPLACE INTO filing_consent (scope,symbol,digest,expires,topics) VALUES (?,?,?,?,?)",
                (
                    scope_for(chat, owner),
                    symbol,
                    _digest(token),
                    self.clock().timestamp() + CONFIRM_SECONDS,
                    topics,
                ),
            )
        details = []
        if REPORT in topics:
            details.append("新定期报告触发 XBorder 重算。")
        if MAJOR in topics:
            details.append(
                "重大公告按标题识别重大重组、收购出售、合同、诉讼仲裁、业绩预警及退市风险，美股限 8-K。新公告触发 XBorder 重算。"
            )
        if REPORT in topics or MAJOR in topics:
            details.append("同一天同类披露合并处理，计算未成功时发送失败提示。")
        if VALUE in topics:
            details.append(
                "估值变化仅比较本私聊有效的 XBorder 默认基准情景各收益率对应价，不主动重算。没有有效估值时只更新订阅状态。"
            )
        return (
            f"订阅 {symbol} · {topics}。每小时检查，持续 30 天。首次只建立基线。"
            "范围有变化时，确认后将替换该标的原有订阅并停止原范围待办。"
            + "".join(details)
            + f"仅发本私聊摘要。最多订阅 {MAX_WATCHES} 只，每个会话每天最多 {DAILY_CAP} 次，"
            f"不发送附件。可用 /tek 停止 {symbol} 取消。\n15 分钟内单独发送\n/tek 确认订阅 {symbol} {token}"
        )

    def confirm(self, chat, owner, symbol, proof):
        scope = scope_for(chat, owner)
        symbol = resolve(symbol)["symbol"]
        now = self.clock().timestamp()
        if (
            not self.started
            or not self.allowed(chat)
            or not _in_pool(self.config(), symbol)
        ):
            raise ValueError("subscription_unavailable")
        with self.dispatch_lock, self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            consent = db.execute(
                "SELECT topics FROM filing_consent WHERE scope=? AND symbol=? AND digest=? AND expires>?",
                (scope, symbol, proof, now),
            ).fetchone()
            if not consent:
                return "确认语无效或已过期，请重新申请。"
            topics = normalize_topics(consent[0])
            db.execute("DELETE FROM filing_consent WHERE scope=?", (scope,))
            self._expire(db, now)
            old = db.execute(
                "SELECT generation,topics FROM filing_watch WHERE scope=? AND symbol=?",
                (scope, symbol),
            ).fetchone()
            if old:
                if old["topics"] == topics:
                    return "本标的已订阅，未重复开启。"
                self._stop_jobs(db, old["generation"])
            elif (
                db.execute(
                    "SELECT count(*) FROM filing_watch WHERE scope=?", (scope,)
                ).fetchone()[0]
                >= MAX_WATCHES
            ):
                return f"每个私聊最多订阅 {MAX_WATCHES} 只股票。"
            db.execute(
                """INSERT OR REPLACE INTO filing_watch
                   (scope,symbol,chat,generation,started,next_at,state,topics)
                   VALUES (?,?,?,?,?,?,'new',?)""",
                (scope, symbol, chat, secrets.token_hex(16), now, now, topics),
            )
        self.arm()
        return f"已订阅 {symbol} · {topics}，首次检查仅记录基线。"

    def remove(self, chat, owner, symbol):
        scope = scope_for(chat, owner)
        symbol = resolve(symbol)["symbol"]
        with self.dispatch_lock, self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "DELETE FROM filing_consent WHERE scope=? AND symbol=?", (scope, symbol)
            )
            row = db.execute(
                "SELECT generation FROM filing_watch WHERE scope=? AND symbol=?",
                (scope, symbol),
            ).fetchone()
            if row:
                self._stop_jobs(db, row[0])
            db.execute(
                "DELETE FROM filing_watch WHERE scope=? AND symbol=?", (scope, symbol)
            )
        self.arm()
        return f"{symbol} 已停止，未确认的订阅也已取消。"

    def describe(self, chat, owner):
        messages = {
            "new": "等待首次检查",
            "ok": "已检查",
            "gap": "公告数据不完整",
            "value_gap": "等待有效 XBorder 估值",
            "both_gap": "公告数据不完整，等待有效 XBorder 估值",
            "denied": "权限或监控池已变化",
            "baseline": "已建立基线",
        }
        events = {
            "sent": "已发送",
            "unknown": "投递待核对",
            "failed": "投递失败",
            "limited": "超过当日预算",
            "reserved": "待提交",
            "running": "研究中",
            "sending": "投递中",
            "error": "任务异常",
            "superseded": "估值已更新或失效，已跳过",
        }
        with self.store.connection() as db:
            rows = db.execute(
                """SELECT w.*,(SELECT e.state FROM filing_events e
              WHERE e.generation=w.generation AND e.state!='baseline' ORDER BY e.created DESC,e.rowid DESC LIMIT 1) AS last
              FROM filing_watch w WHERE w.scope=? AND w.started>? ORDER BY w.symbol""",
                (
                    scope_for(chat, owner),
                    self.clock().timestamp() - LIFETIME,
                ),
            ).fetchall()
        lines = []
        for r in rows:
            expiry = datetime.fromtimestamp(r["started"] + LIFETIME, SH).strftime(
                "%m-%d %H:%M"
            )
            lines.append(
                " · ".join(
                    filter(
                        None,
                        [
                            r["symbol"],
                            r["topics"],
                            messages.get(r["state"]),
                            events.get(r["last"]),
                            f"{expiry} 到期",
                        ],
                    )
                )
            )
        return "\n".join(lines) or "没有生效的主动研究订阅。"

    def _live(self, row):
        if (
            not self.started
            or not self.allowed(row["chat"])
            or not _in_pool(self.config(), row["symbol"])
        ):
            return False
        with self.store.connection() as db:
            return bool(
                db.execute(
                    "SELECT 1 FROM filing_watch WHERE generation=? AND started>?",
                    (row["generation"], self.clock().timestamp() - LIFETIME),
                ).fetchone()
            )

    def _revoke(self, gen, due):
        with self.dispatch_lock, self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._stop_jobs(db, gen)
            db.execute(
                "UPDATE filing_watch SET next_at=?,state='denied',checked=NULL,last_value=NULL WHERE generation=?",
                (due, gen),
            )

    def _scan(self, row, at, ctx):
        now = at.timestamp()
        gen = row["generation"]
        # Fold missed intervals to the latest due slot, without hourly backfill.
        due = row["next_at"] + (int((now - row["next_at"]) // INTERVAL) + 1) * INTERVAL
        if not self._live(row):
            self._revoke(gen, due)
            return
        topics = set(normalize_topics(row["topics"]).split())
        items, point = [], None
        if topics & {REPORT, MAJOR}:
            try:
                if self.fetcher_factory:
                    source = self.fetcher_factory()
                else:
                    from ..data.announcement_fetcher import AnnouncementFetcher

                    source = AnnouncementFetcher(self.config())
                items = disclosures(
                    source,
                    row["symbol"],
                    at,
                    ctx.cancel_event.is_set,
                    classify=lambda item, origin: disclosure_kind(item, origin, topics),
                )
            except Exception:  # noqa: BLE001 - a disclosure outage cannot suppress a valid price change
                items = None
        if VALUE in topics and not ctx.cancel_event.is_set() and self._live(row):
            try:
                point = latest_point(self.jobs, row["scope"], row["symbol"], at)
            except Exception as exc:  # noqa: BLE001 - invalid packages never become baselines
                logger.warning("Valuation check deferred (%s)", type(exc).__name__)
        if ctx.cancel_event.is_set() or not self._live(row):
            return
        midnight = (
            at.astimezone(SH)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT checked,last_value FROM filing_watch WHERE generation=? AND next_at<=?",
                (gen, now),
            ).fetchone()
            if not old:
                return
            baseline = old["checked"] is None
            before = json.loads(old["last_value"]) if old["last_value"] else None
            status = "baseline" if baseline or (point and not before) else "ok"
            if items is None:
                status = "gap"
            if VALUE in topics and not point:
                status = "both_gap" if items is None else "value_gap"
            db.execute(
                """UPDATE filing_watch SET checked=?,next_at=?,state=?,last_value=?
                   WHERE generation=?""",
                (
                    now if items is not None else old["checked"],
                    due,
                    status,
                    json.dumps(point) if point else old["last_value"],
                    gen,
                ),
            )
            candidates = [
                (item, baseline or not newer_than_subscription(item, row["started"]))
                for item in (items or [])
            ]
            if point and price_change(before, point, row["started"]):
                candidates.append(
                    (
                        {
                            "key": _digest(f"valuation:{row['symbol']}:{point['id']}"),
                            "day": at.astimezone(SH).date().isoformat(),
                            "kind": VALUE,
                        },
                        False,
                    )
                )
            for item, is_baseline in candidates:
                state = "baseline" if is_baseline else "reserved"
                if state == "reserved":
                    used = db.execute(
                        """SELECT count(*) FROM filing_events WHERE scope=? AND created>=?
                            AND state NOT IN ('baseline','limited')""",
                        (row["scope"], midnight),
                    ).fetchone()[0]
                    if used >= DAILY_CAP:
                        state = "limited"
                inserted = db.execute(
                    """INSERT OR IGNORE INTO filing_events
                    VALUES (?,?,?,?,?,?,?,?,NULL,NULL)""",
                    (
                        row["scope"],
                        row["symbol"],
                        gen,
                        item["key"],
                        item["day"],
                        item["kind"],
                        now,
                        state,
                    ),
                ).rowcount
                if inserted and state == "reserved" and item["kind"] == VALUE:
                    db.execute(
                        "INSERT INTO filing_changes VALUES (?,?,?,?)",
                        (gen, item["key"], old["last_value"], point["id"]),
                    )
            db.execute(
                "DELETE FROM filing_events WHERE created<? AND state NOT IN ('reserved','running','sending')",
                (now - LIFETIME,),
            )

    def _advance(self, event, ctx):
        if ctx.cancel_event.is_set() or not self.started:
            return
        if not self._live(event):
            self._revoke(event["generation"], self.clock().timestamp() + INTERVAL)
            return
        key = (event["scope"], event["fingerprint"])
        message = "filing:" + event["fingerprint"]
        with self.dispatch_lock:
            if not self._live(event):
                return
            if event["kind"] != VALUE and event["state"] == "reserved":
                job = self.jobs.submit(
                    event["scope"],
                    message,
                    {"op": "get", "symbols": [event["symbol"]]},
                    filing=True,
                )
                with self.store.connection() as db:
                    db.execute(
                        "UPDATE filing_events SET state='running',job=? WHERE scope=? AND fingerprint=? AND state='reserved'",
                        (job, *key),
                    )
                return
        if event["kind"] == VALUE:
            with self.store.connection() as db:
                change = db.execute(
                    "SELECT previous,snapshot FROM filing_changes WHERE generation=? AND fingerprint=?",
                    (event["generation"], event["fingerprint"]),
                ).fetchone()
            latest = latest_point(
                self.jobs, event["scope"], event["symbol"], self.clock()
            )
            if not latest or not change or latest["id"] != change["snapshot"]:
                with self.store.connection() as db:
                    db.execute(
                        "UPDATE filing_events SET state='superseded' WHERE scope=? AND fingerprint=? AND state='reserved'",
                        key,
                    )
                return
            body = change_summary(
                event["symbol"], json.loads(change["previous"]), latest
            )
        else:
            response = self.jobs.query(
                event["scope"],
                message,
                {"op": "status", "job_id": event["job"]},
                message,
            )
            if response["state"] in ("queued", "running"):
                return
            body = _summary(event, response)
        with self.dispatch_lock:
            if (
                ctx.cancel_event.is_set()
                or not self._live(event)
                or not ctx.mark_side_effect("private_summary")
            ):
                return
            with self.store.connection() as db:
                if not db.execute(
                    "UPDATE filing_events SET state='sending' WHERE scope=? AND fingerprint=? AND state=?",
                    (*key, "reserved" if event["kind"] == VALUE else "running"),
                ).rowcount:
                    return
            receipt = {}
            try:
                receipt = self.send(event["chat"], body) or {}
            except Exception:  # noqa: BLE001 - fail closed on external source or transport failure
                logger.warning("Research summary transport outcome unknown")
            status = receipt.get("outcome") if isinstance(receipt, dict) else "unknown"
            if not isinstance(receipt, dict):
                receipt = {}
            if status == "sent" and not receipt.get("platform_message_id"):
                status = "unknown"
            with self.store.connection() as db:
                db.execute(
                    "UPDATE filing_events SET state=?,receipt=? WHERE scope=? AND fingerprint=? AND state='sending'",
                    (
                        status if status in ("sent", "failed") else "unknown",
                        receipt.get("platform_message_id"),
                        *key,
                    ),
                )

    def _poll(self, payload, ctx):
        at = self.clock()
        try:
            with self.store.connection() as db:
                self._expire(db, at.timestamp())
                row = db.execute(
                    """SELECT * FROM filing_watch WHERE next_at<=? AND started>?
                          ORDER BY next_at,generation LIMIT 1""",
                    (at.timestamp(), at.timestamp() - LIFETIME),
                ).fetchone()
            if row and not ctx.cancel_event.is_set():
                try:
                    self._scan(dict(row), at, ctx)
                except Exception as exc:  # noqa: BLE001 - isolate a single subscription
                    logger.warning("Filing check deferred (%s)", type(exc).__name__)
                    with self.store.connection() as db:
                        db.execute(
                            "UPDATE filing_watch SET next_at=?,state='gap' WHERE generation=? AND next_at<=?",
                            (
                                at.timestamp() + INTERVAL,
                                row["generation"],
                                at.timestamp(),
                            ),
                        )
            with self.store.connection() as db:
                events = db.execute(
                    """SELECT e.*,w.chat FROM filing_events e JOIN filing_watch w USING(generation)
                        WHERE e.state IN ('reserved','running') AND w.started>? ORDER BY e.created LIMIT ?""",
                    (at.timestamp() - LIFETIME, DAILY_CAP),
                ).fetchall()
            for event in events:
                try:
                    self._advance(dict(event), ctx)
                except Exception as exc:  # noqa: BLE001 - isolate a single subscription
                    logger.warning(
                        "Filing research could not advance (%s)", type(exc).__name__
                    )
                    with self.store.connection() as db:
                        db.execute(
                            "UPDATE filing_events SET state='error' WHERE scope=? AND fingerprint=? AND state IN ('reserved','running')",
                            (event["scope"], event["fingerprint"]),
                        )
            return RunResult()
        finally:
            self.arm()
