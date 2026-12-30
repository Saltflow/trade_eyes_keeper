"""Authenticated two-message proposals for stock, oil and ETF option triggers."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from jsonschema import Draft202012Validator

from ..data.oil_prices import SERIES, series_spec
from ..triggers.facts import load_trigger_facts, monitored_symbols
from ..triggers.models import normalize_spec, now_utc, timestamp
from ..triggers.store import TriggerStore
from ..triggers.valuation_bindings import audience, evaluate_line, observe, satisfies
from . import MAX_SYMBOLS, REUSE, Rejected, funds, reference
from .contracts import result
from .identity import resolve
from .snapshots import select

HERE = Path(__file__).parent
PREVIEW = json.loads((HERE / "valuation_trigger_preview.json").read_bytes())
PREVIEW["properties"]["lines"]["maxItems"] = MAX_SYMBOLS
CONFIRM = json.loads((HERE / "valuation_trigger_confirm.json").read_bytes())
# User policy of 2026-12-13 (§2.3, 2.6). The caller can override the defaults.
TTL = timedelta(minutes=15)
EDGE_COOLDOWN = 86400
DEFAULTS = {k: v["default"] for k, v in PREVIEW["properties"].items() if "default" in v}


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _scope(owner: str, chat: str, message: str) -> str:
    if not all(isinstance(v, str) and v.strip() for v in (owner, chat, message)):
        raise Rejected("denied", "permission")
    return _digest(json.dumps(["feishu", chat, owner]))


def _sampling(config: dict, now: datetime) -> dict:
    if (config.get("scheduler") or {}).get("data_collection_mode") == "three_daily":
        from ..personal_monitor.tasks import collection_status

        status = collection_status(config, now)
        return {
            "mode": "three_daily",
            "slots": status["slots"],
            "timezone": status["timezone"],
        }
    from ..triggers.runtime import TriggerRuntime

    return {"mode": "interval", "seconds": TriggerRuntime.POLL_SECONDS}


def _key(line: dict) -> tuple:
    c = line["condition"]
    field = "rate" if "rate" in c else "hurdle"
    return line["identity"]["symbol"], c["scenario"], field, Decimal(str(c[field]))


def _reference_warnings(rules: list[dict]) -> list[str]:
    return list(
        dict.fromkeys(
            reference.disclosure(rule["snapshot_ref"]["quality"])
            for rule in rules
            if rule["snapshot_ref"].get("reference")
        )
    )


def _expand(view: dict, line: dict) -> list[dict]:
    if view.get("research_kind") == "conditional":
        raise Rejected("threshold_unusable", message="条件估值仅供研究，不能挂线。")
    if "fund" in view or view.get("product") in funds.PRODUCTS:
        raise Rejected("fund_trigger_unsupported", message=funds.UNSUPPORTED)
    if view.get("reference"):
        if any(
            line.get("rate") != view["scenarios"][name]["rate"]
            for name in line["scenarios"]
        ):
            raise Rejected("reference_rate_mismatch", message=reference.CLARIFY)
        item = select(view, {"scenarios": line["scenarios"]})
    else:
        if "hurdle" not in line or Decimal(str(line["hurdle"])) not in {
            Decimal(str(x)) for x in view["grid"]
        }:
            raise Rejected("threshold_unusable")
        item = select(
            view, {"scenarios": line["scenarios"], "hurdles": [line["hurdle"]]}
        )
    if item["state"] == "unvalued":
        raise Rejected("threshold_unusable", message="快照拒估或不可比较，不能挂线。")
    identity = item["identity"]
    if item["currency"] != identity["currency"]:
        raise Rejected("identity_mismatch")
    # TEK quote paths use five-digit HK, unsuffixed mainland and dashed US codes.
    code = identity["quote_code"]
    if identity["market"] == "HK":
        code = code.zfill(5)
    rules = []
    for scenario in line["scenarios"]:
        row = item["scenarios"].get(scenario)
        if not row:
            raise Rejected("scenario_missing", message=f"{scenario} 情景缺失或不可比。")
        ref = {
            k: item[k]
            for k in (
                "snapshot_id",
                "quote_as_of",
                "envelope_sha256",
                "model_version",
                "model_fingerprint",
                "producer_version",
                "published_at",
            )
        }
        if item.get("reference"):
            value = row["price"]
            binding = {"rate": row["rate"]}
            ref.update(
                reference=True,
                schema=item["schema"],
                quality=item["quality"],
                path=f"scenarios.{scenario}.price",
                rate_path=f"scenarios.{scenario}.rate",
                unit=item["unit"],
                reference_policy=item["reference_policy"],
            )
            basis = item["quality"]["reference_basis"]
        else:
            key, value = next(iter(row["hurdle_prices_quote"].items()))
            binding = {"hurdle": line["hurdle"]}
            ref["path"] = f'stock.scenarios.{scenario}.hurdle_prices_quote["{key}"]'
            basis = " / ".join(
                [
                    item["valuation_basis"],
                    item["value_kind"],
                    row["cash_flow_basis"],
                    row["terminal_mode"],
                ]
            )
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise Rejected("threshold_unusable")
        if item.get("job_id"):
            ref["job_id"] = item["job_id"]
        rules.append(
            {
                "identity": identity,
                "snapshot_ref": ref,
                "gaps": item["gaps"],
                "model_basis": basis,
                "condition": {
                    "field": f"quotes.{code}.last",
                    "op": "lte",
                    "value": value,
                    "currency": item["currency"],
                    "scenario": scenario,
                    **binding,
                },
            }
        )
    return rules


def _existing(db, owner: str, chat: str, args: dict) -> tuple[int, list]:
    if args["action"] == "create":
        return 0, []
    group = db.execute(
        "SELECT * FROM valuation_groups WHERE id=? AND owner=? "
        "AND chat=? AND removed=0",
        (args["group_id"], owner, chat),
    ).fetchone()
    if not group:
        raise Rejected("rule_conflict")
    rows = db.execute(
        "SELECT v.*,d.state,d.revision,s.fired_once,s.last_fired_at "
        "FROM valuation_lines v JOIN trigger_definitions d USING(owner,number) "
        "JOIN trigger_state s USING(owner,number) WHERE group_id=? AND d.state!='deleted' "
        "ORDER BY number",
        (group["id"],),
    )
    rules = []
    for r in rows:
        rule = json.loads(r["rule"])
        rules.append(
            dict(
                rule,
                number=r["number"],
                revision=r["revision"],
                status=r["state"],
                blocked=r["blocked"],
                last_fired_at=r["last_fired_at"],
                consumed=bool(r["fired_once"] and rule["policy"] == "once"),
            )
        )
    if not rules:
        raise Rejected("rule_conflict")
    return group["revision"], rules


def _oil_rule(oil: dict, config: dict, profiles, scope: str) -> dict:
    identity = resolve(oil["symbol"])
    if identity["symbol"] != resolve("00883")["symbol"]:
        raise Rejected("identity_mismatch")
    key = oil["series_id"]
    if key not in SERIES or SERIES[key][0] != oil["benchmark"]:
        raise Rejected("series_unavailable")
    if type(oil["value"]) not in (float, int) or not math.isfinite(oil["value"]):
        raise Rejected("invalid_request", "parse")
    profile = None
    basis = "默认模型，外部价格仅用于触发"
    if oil["on_hit"] == "fixed_profile":
        saved = profiles.load(scope, oil["profile_id"], prepared=True)
        if saved["identity"] != identity:
            raise Rejected("profile_mismatch")
        profile = {
            k: saved[k]
            for k in ("profile_id", "profile_hash", "model_version", "overrides")
        }
        value = profile["overrides"][0]["value"]
        basis = f"固定配方，显式预测期三情景公司实现油价 {value} USD/bbl，残余期沿用模型；外部价格仅用于触发"
    return {
        "kind": "oil_price",
        "identity": dict(identity, name="中国海油"),
        "condition": {
            "field": f"commodities.{key}.last",
            "op": "lte",
            "value": oil["value"],
            "unit": oil["unit"],
        },
        "series": series_spec(key, config),
        "on_hit": oil["on_hit"],
        "profile_ref": profile,
        "model_basis": basis,
        "snapshot_ref": {},
        "gaps": [],
    }


def _option_rule(raw: dict) -> dict:
    from ..triggers.option_watch import condition
    from .bear_call import COLLAR_TIERS

    strategy, symbol = raw["strategy"], raw["symbol"]
    locked = raw.get("locked", 0)
    single = raw["operation"] == "value"
    # One standard M contract covers 10,000 units. Never infer units from exposure.
    needs_units = strategy in {"covered_call", "collar"} or (
        single and strategy == "protective_put"
    )
    if type(locked) is not int or (needs_units and locked < 10_000):
        raise Rejected(
            "assumption_ambiguous",
            message="请明确同标的可锁定份额（单笔保护性认沽为已持有份额），一组至少 10,000 份。",
        )
    schema = PREVIEW["properties"]["option"]["properties"]["params"]["properties"]
    keys = ["fee", "slip"]
    if single:
        keys.extend(("method", "first", "last", "markup"))
    p = {k: schema[k]["default"] for k in keys} | raw["params"]
    if (
        any(not math.isfinite(v) for k, v in p.items() if k != "method")
        or (
            single
            and not (
                type(p["first"]) is type(p["last"]) is int and p["first"] <= p["last"]
            )
        )
        or (not single and p["loss"] >= p["shock"])
    ):
        raise Rejected("invalid_request", message="请检查期限、损失上限与到期跌幅。")
    option = dict(raw, locked=locked, params=p)
    basis = "单笔期望简单年化" if single else "敞口到期压力损失"
    if not single and strategy == "collar":
        tier = option.get("tier", "book")
        basis += " · " + COLLAR_TIERS[tier]
        if tier == "book":
            option.pop("tier", None)  # Keep existing condition identities.
    return {
        "kind": "option",
        "identity": {"symbol": symbol, "market": "A", "currency": "CNY"},
        "condition": condition(option),
        "option": option,
        "model_basis": basis,
        "snapshot_ref": {},
        "gaps": [],
    }


def _spec(rule: dict, chat: str) -> dict:
    c = rule["condition"]
    oil = rule.get("kind") == "oil_price"
    label = (
        f"{rule['identity']['symbol']} 期权 {rule['option']['strategy']} · {rule['model_basis']}"
        if "option" in rule
        else f"00883 估值 {rule['series']['benchmark']} ≤ {c['value']} USD/bbl"
        if oil
        else f"{reference.NOTICE} {rule['identity']['symbol']} {c['scenario']} {c['rate']:.0%}"
        if "rate" in c
        else f"估值 {rule['identity']['symbol']} {c['scenario']} {c['hurdle']}"
    )
    return normalize_spec(
        {
            "label": label,
            "condition": {k: c[k] for k in ("field", "op", "value")},
            "match_policy": rule["policy"],
            "cooldown_seconds": rule["cooldown_seconds"] or EDGE_COOLDOWN,
            "actions": [{"kind": rule["report"], "payload": {"chat_id": chat}}],
        },
        oil_binding=oil,
        option_binding="option" in rule,
    )


class ValuationTriggers:
    def __init__(
        self,
        store: TriggerStore,
        jobs,
        config_provider,
        *,
        clock=now_utc,
        fact_loader=load_trigger_facts,
    ):
        self.store, self.jobs, self.config = store, jobs, config_provider
        self.clock, self.load = clock, fact_loader

    def _plan(self, owner, chat, scope, args, *, recheck=False, original_text=""):
        config, now = self.config(), self.clock()
        action = args["action"]
        channels, route = audience(config, chat)
        with self.store._connection() as db:
            db.execute("BEGIN")
            revision, before = _existing(db, owner, chat, args)
        sampling = _sampling(config, now)
        rules = []
        if "kind" in args:
            if before and before[0].get("kind", "stock_price") != args["kind"]:
                raise Rejected("rule_conflict")
            options = {k: args.get(k, v) for k, v in DEFAULTS.items()}
            options["cooldown_seconds"] = (
                args.get("cooldown_seconds", EDGE_COOLDOWN)
                if options["policy"] == "edge"
                else None
            )
            # Reject durations outside the timestamp representation before display.
            if options["valid_days"] > (date.max - now.date()).days:
                raise Rejected("invalid_request", "parse")
        if "oil" in args or "option" in args:
            rule = (
                _option_rule(args["option"])
                if "option" in args
                else _oil_rule(args["oil"], config, self.jobs.snapshots.profiles, scope)
            )
            if action == "renew" and before[0]["consumed"]:
                raise Rejected(
                    "rule_conflict", message="一次规则已消费，重新监控须明确替换。"
                )
            rules.append(
                dict(
                    rule,
                    **options,
                    sampling=sampling,
                    audience_hash=route,
                    status="active",
                )
            )
        elif "lines" in args:
            fingerprint = self.jobs.runner.fingerprint()
            views, seen = {}, set()
            consumed = {_key(r) for r in before if r["consumed"]}
            for line in args["lines"]:
                sid = line["snapshot_id"]
                if sid not in views:
                    views[sid] = self.jobs.snapshots.by_id(scope, sid, fingerprint, now)
                if not views[sid]:
                    raise Rejected("snapshot_unavailable")
                for rule in _expand(views[sid], line):
                    key = (_key(rule), sid)
                    if key in seen:
                        raise Rejected("rule_conflict")
                    seen.add(key)
                    used = action == "renew" and _key(rule) in consumed
                    if used and options["policy"] != "once":
                        raise Rejected(
                            "rule_conflict",
                            message="已消费的一次规则需明确替换后才能重挂。",
                        )
                    rules.append(
                        dict(
                            rule,
                            **options,
                            sampling=sampling,
                            audience_hash=route,
                            status="consumed" if used else "active",
                        )
                    )
            names = [
                s for line in args["lines"] if "rate" in line for s in line["scenarios"]
            ]
            if names and not recheck:
                reference.check_reference_request(original_text, names, preview=True)
        else:
            if action == "resume" and "series" in before[0]:
                old = before[0]
                if old["consumed"]:
                    raise Rejected("rule_conflict")
                ref = old["profile_ref"]
                if ref:
                    saved = self.jobs.snapshots.profiles.load(
                        scope, ref["profile_id"], prepared=True
                    )
                    if saved["profile_hash"] != ref["profile_hash"]:
                        raise Rejected("profile_mismatch")
            if action == "resume" and not any(r["status"] == "paused" for r in before):
                raise Rejected("rule_conflict")
            if action == "resume" and any(
                not r["consumed"]
                and (
                    r["blocked"]
                    or now >= timestamp(r["expires_at"])
                    or r["audience_hash"] != route
                    or r["sampling"] != sampling
                )
                for r in before
            ):
                raise Rejected(
                    "rule_conflict",
                    message="已过期、不可比或受众/采样已变，请重新预览续期。",
                )
            status = {"resume": "active", "remove": "deleted", "pause": "paused"}[
                action
            ]
            for r in before:
                rules.append(
                    dict(
                        r,
                        status="consumed"
                        if r["consumed"] and action != "remove"
                        else status,
                    )
                )
        paths = {r["condition"]["field"] for r in rules if r["status"] == "active"}
        snapshot = None
        if paths:
            if sampling.get("slots") == []:
                raise Rejected(
                    "quote_unavailable", message="当前未配置可用行情采样时段。"
                )
            if not channels:
                raise Rejected("audience_unavailable")
        # A preview has no market collection slot. Only the ordinary TEK
        # evaluation batch may sample the option book and decide a match.
        if paths and "option" not in rules[0]:
            snapshot = self.load(
                paths, config, as_of=now, clock=self.clock, budget_seconds=30
            )
            now = self.clock()
            monitored = set(monitored_symbols(config))
            for rule in rules:
                if rule["status"] != "active":
                    continue
                obs, reason = observe(rule, snapshot, now)
                field = rule["condition"]["field"]
                fact = snapshot.resolve(field)
                if "series" in rule:
                    if reason and not (
                        reason == "stale"
                        and fact.as_of
                        and fact.as_of <= now
                        and fact.oil
                        and fact.oil.get("refresh") == "ok"
                    ):
                        raise Rejected("series_unavailable", message=reason)
                    rule["last_sample"] = {
                        "last": fact.value,
                        "source_time": fact.as_of.isoformat(),
                        "refresh": fact.oil["refresh"],
                        "stale": bool(reason),
                    }
                elif reason in ("not_comparable", "currency_mismatch") or (
                    field.split(".")[1] not in monitored
                    and not recheck
                    and not obs
                    and not (
                        fact.security == field.split(".")[1]
                        and fact.source
                        and fact.currency == rule["condition"]["currency"]
                        and fact.as_of
                        and fact.as_of <= now
                        and fact.value
                        and fact.value > 0
                        and fact.status == "stale"
                    )
                ):
                    raise Rejected("quote_unavailable", message=reason)
                rule.update(
                    observed=obs,
                    satisfied=satisfies(rule, obs),
                    quote_status=reason or "valid",
                )
        return {
            "args": args,
            "revision": revision,
            "diff": {"before": before, "action": action},
            "rules": rules,
            "audience": channels,
            "audience_hash": route,
        }, snapshot

    def preview(
        self,
        owner: str,
        chat: str,
        message_id: str,
        args: dict,
        *,
        original_text: str = "",
    ) -> dict:
        request = uuid4().hex
        try:
            scope = _scope(owner, chat, message_id)
            if isinstance(args, dict) and (
                args.get("kind") in ("fund_price", "etf_price", "reit_price")
                or args.get("product") in funds.PRODUCTS
                or (
                    isinstance(args.get("lines"), list)
                    and any(
                        isinstance(line, dict) and line.get("product") in funds.PRODUCTS
                        for line in args["lines"]
                    )
                )
            ):
                raise Rejected("fund_trigger_unsupported", message=funds.UNSUPPORTED)
            if (
                not Draft202012Validator(PREVIEW).is_valid(args)
                or any(
                    type(args[k]) is not int
                    for k in ("valid_days", "cooldown_seconds")
                    if k in args
                )
                or any(
                    type(rate) not in (int, float) or not math.isfinite(rate)
                    for line in args.get("lines", [])
                    for rate in [line.get("rate", line.get("hurdle"))]
                )
            ):
                raise Rejected("invalid_request", "parse")
            plan, _ = self._plan(owner, chat, scope, args, original_text=original_text)
            body = json.dumps(plan, allow_nan=False, sort_keys=True)
            token = "vt_" + uuid4().hex
            with self.store.transaction() as db:
                db.execute(
                    "INSERT INTO valuation_proposals"
                    "(digest,preview_id,owner,chat,message,body,checksum) VALUES(?,?,?,?,?,?,?)",
                    (
                        _digest(token),
                        request,
                        owner,
                        chat,
                        message_id,
                        body,
                        _digest(body),
                    ),
                )
            warnings = _reference_warnings(plan["rules"])
            if any(
                r.get("satisfied") and r["status"] == "active" for r in plan["rules"]
            ):
                warnings.append(
                    "油价已满足，确认复查仍满足将立即命中并估值一次，随后排队投递完整报告。"
                    if "series" in plan["rules"][0]
                    else "已有价格线满足，确认复查仍满足将立即命中并排队投递完整报告。"
                )
            if args["action"] == "replace":
                warnings.append("替换将重置命中状态，包括已消费的一次规则。")
            data = dict(
                plan,
                preview_id=request,
                confirmation_token=token,
                expires_at=(self.clock() + TTL).isoformat(),
            )
            return result(request, "requires_confirmation", data, warnings=warnings)
        except Rejected as exc:
            return result(request, exc.state, {}, exc.error)
        except (ValueError, TypeError, OverflowError, sqlite3.Error, OSError):
            return result(request, "failed", {}, Rejected("invalid_request").error)

    def activate(self, owner: str, chat: str, message_id: str, token: str) -> bool:
        """Only the host calls this after successful preview display."""
        with self.store.transaction() as db:
            return bool(
                db.execute(
                    "UPDATE valuation_proposals SET expires=? WHERE digest=? "
                    "AND owner=? AND chat=? AND message=? AND expires IS NULL",
                    (
                        (self.clock() + TTL).isoformat(),
                        _digest(token),
                        owner,
                        chat,
                        message_id,
                    ),
                ).rowcount
            )

    def confirm(
        self, owner: str, chat: str, message_id: str, args: dict, original_text: str
    ) -> dict:
        if (
            not Draft202012Validator(CONFIRM).is_valid(args)
            or original_text != "确认估值规则 " + args["confirmation_token"]
        ):
            return result(
                uuid4().hex,
                "denied",
                {},
                Rejected("confirmation_required", "permission").error,
            )
        return self.confirm_digest(
            owner, chat, message_id, _digest(args["confirmation_token"])
        )

    def _read(self, db, owner, chat, message, digest):
        row = db.execute(
            "SELECT * FROM valuation_proposals WHERE digest=? AND owner=? AND chat=?",
            (digest, owner, chat),
        ).fetchone()
        if not row or row["message"] == message or not row["expires"]:
            raise Rejected("confirmation_mismatch", "permission")
        if not row["receipt"] and self.clock() >= timestamp(row["expires"]):
            raise Rejected("confirmation_expired", "permission")
        if _digest(row["body"]) != row["checksum"]:
            raise Rejected("preview_changed")
        return row

    def confirm_digest(
        self, owner: str, chat: str, message_id: str, token_digest: str
    ) -> dict:
        """Internal ingress only, after exact raw-text authentication."""
        request = uuid4().hex
        authenticated = False
        try:
            scope = _scope(owner, chat, message_id)
            with self.store._connection() as db:
                row = self._read(db, owner, chat, message_id, token_digest)
            if row["receipt"]:
                return json.loads(row["receipt"])
            authenticated = True
            plan = json.loads(row["body"])
            args = plan["args"]
            fresh, snapshot = self._plan(owner, chat, scope, args, recheck=True)
            with self.store.transaction() as db:
                row = self._read(db, owner, chat, message_id, token_digest)
                if row["receipt"]:
                    return json.loads(row["receipt"])
                now = self.clock()
                if (
                    json.loads(row["body"]) != plan
                    or _existing(db, owner, chat, args)
                    != (plan["revision"], plan["diff"]["before"])
                    or audience(self.config(), chat)[1] != plan["audience_hash"]
                ):
                    raise Rejected("preview_changed")
                self._verify(plan, fresh, snapshot, now)
                data = self._commit(
                    db, owner, chat, row["preview_id"], plan, snapshot, now
                )
                receipt = result(
                    request,
                    "committed",
                    data,
                    warnings=_reference_warnings(data["rules"]),
                )
                db.execute(
                    "UPDATE valuation_proposals SET confirmed_message=?, receipt=? "
                    "WHERE digest=?",
                    (message_id, json.dumps(receipt), token_digest),
                )
                return receipt
        except Rejected as exc:
            if authenticated and str(exc) != "confirmation_expired":
                # Changed evidence invalidates the original authorization, even
                # if the price or route later returns to its earlier value.
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE valuation_proposals SET expires=? WHERE digest=? "
                        "AND receipt IS NULL AND owner=? AND chat=?",
                        (self.clock().isoformat(), token_digest, owner, chat),
                    )
            state = {
                "confirmation_expired": "expired",
                "confirmation_mismatch": "denied",
            }.get(str(exc), exc.state)
            return result(request, state, {}, exc.error)
        except (ValueError, TypeError, OverflowError, sqlite3.Error, OSError):
            return result(
                request, "failed", {}, Rejected("commit_failed", "commit").error
            )

    @staticmethod
    def _verify(plan, fresh, snapshot, now):
        for old, new in zip(plan["rules"], fresh["rules"]):
            if "lines" in plan["args"] and (
                now - timestamp(new["snapshot_ref"]["published_at"]) >= REUSE
            ):
                raise Rejected("snapshot_unavailable")
            if new["status"] != "active":
                continue
            if "expires_at" in new and now >= timestamp(new["expires_at"]):
                raise Rejected("preview_changed")
            if "option" in new:
                continue
            observed, _ = observe(new, snapshot, now)
            if satisfies(new, observed) and not old.get("satisfied"):
                raise Rejected(
                    "preview_changed",
                    message="行情已转为满足，确认后会立即发送，请重新预览。",
                )
            if "series" in new:
                new["last_sample"] = old["last_sample"]
            for key in ("satisfied", "observed", "quote_status"):
                new[key] = old.get(key)
        if fresh != plan:
            raise Rejected("preview_changed")

    def _commit(self, db, owner, chat, preview, plan, snapshot, now):
        args = plan["args"]
        action = args["action"]
        group = args.get("group_id") or uuid4().hex
        revision = plan["revision"] + 1
        stamp = now.isoformat()
        if action == "create":
            db.execute(
                "INSERT INTO valuation_groups VALUES (?,?,?,?,0)",
                (group, owner, chat, revision),
            )
        else:
            db.execute(
                "UPDATE valuation_groups SET revision=?,removed=? WHERE id=?",
                (revision, int(action == "remove"), group),
            )
        before = plan["diff"]["before"]
        if action in ("replace", "renew"):
            for old in before:
                self._change(db, owner, old["number"], "deleted", stamp)
        committed = []
        for index, rule in enumerate(plan["rules"]):
            if "kind" in args:
                item = self.store._insert(
                    db, owner, _spec(rule, chat), f"valuation:{preview}:{index}", stamp
                )
                number = item["number"]
                rule.update(
                    effective_at=stamp,
                    expires_at=(now + timedelta(days=rule["valid_days"])).isoformat(),
                )
                db.execute(
                    "INSERT INTO valuation_lines VALUES(?,?,?,?,?,?,NULL)",
                    (owner, number, chat, group, revision, json.dumps(rule)),
                )
                if rule["status"] == "consumed":
                    self.store.record_state(owner, number, {"fired_once": 1}, db=db)
                    self.store._finish_if_settled(db, owner, number, stamp)
            else:
                number = rule["number"]
                # An already consumed once may still have a pending delivery.
                # Pause revokes that delivery without re-arming the line.
                if (
                    action == "pause"
                    and rule["status"] == "consumed"
                    and before[index]["status"] == "active"
                ):
                    self._change(db, owner, number, "paused", stamp)
                elif (
                    rule["status"] != "consumed"
                    and before[index]["status"] != rule["status"]
                ):
                    self._change(db, owner, number, rule["status"], stamp)
                item = self.store.get(owner, number, db=db)
            entry = dict(rule, number=number, revision=item["revision"])
            if rule["status"] == "active" and "option" not in rule:
                item["valuation_binding"] = rule
                obs, reason = observe(rule, snapshot, now)
                entry.update(
                    observed=obs,
                    satisfied=satisfies(rule, obs),
                    quote_status=reason or "valid",
                )
                created, _ = evaluate_line(
                    self.store, db, item, snapshot, now, "confirm:" + preview
                )
                if created:
                    entry.update(
                        occurrence_id=created[0]["occurrence_key"],
                        observed=created[0]["context"]["valuation_hit"]["observed"],
                    )
                    if rule["policy"] == "once":
                        entry["status"] = "consumed"
            committed.append(entry)
        return {"group_id": group, "revision": revision, "rules": committed}

    def _change(self, db, owner, number, state, stamp):
        db.execute(
            "UPDATE trigger_definitions SET state=?,revision=revision+1,updated_at=? "
            "WHERE owner=? AND number=?",
            (state, stamp, owner, number),
        )
        if state != "active":
            self.store._cancel(db, owner, number, stamp)
