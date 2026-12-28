"""Confirmed valuation rules in the trigger transaction. No valuation engine dependency."""

from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from ..notification.settings import channel_enabled
from .facts import MAX_LIVE_QUOTE_AGE_SECONDS, FactValue
from .models import timestamp

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS valuation_proposals(
       digest TEXT PRIMARY KEY, preview_id TEXT UNIQUE, owner TEXT, chat TEXT,
       message TEXT, body TEXT NOT NULL, checksum TEXT NOT NULL, expires TEXT,
       confirmed_message TEXT, receipt TEXT)""",
    """CREATE TABLE IF NOT EXISTS valuation_groups(
       id TEXT PRIMARY KEY, owner TEXT, chat TEXT, revision INTEGER, removed INTEGER)""",
    """CREATE TABLE IF NOT EXISTS valuation_lines(
       owner TEXT, number INTEGER, chat TEXT, group_id TEXT, generation INTEGER,
       rule TEXT NOT NULL, blocked TEXT, PRIMARY KEY(owner,number),
       FOREIGN KEY(owner,number) REFERENCES trigger_definitions(owner,number))""",
    """CREATE INDEX IF NOT EXISTS valuation_group_lines ON
       valuation_lines(group_id,generation)""",
)

# The regular quote provider uses this live window. Three-daily trades have
# already passed its exchange/closing-auction test at collection time.
LIVE_WINDOW = timedelta(seconds=MAX_LIVE_QUOTE_AGE_SECONDS)


def audience(config: dict, chat: str) -> tuple[list[str], str]:
    destinations = {
        "email": (config.get("email") or {}).get("receiver_email"),
        "feishu": chat,
        "telegram": ((config.get("notification") or {}).get("telegram") or {}).get(
            "chat_id"
        )
        or os.getenv("TELEGRAM_CHAT_ID", ""),
    }
    enabled = {
        name: value
        for name, value in destinations.items()
        if channel_enabled(config, name)
    }
    return list(enabled), hashlib.sha256(
        json.dumps(enabled, sort_keys=True).encode()
    ).hexdigest()


def _oil_observation(rule: dict, fact: FactValue, now: datetime, since):
    info = fact.oil
    series = rule["series"]
    if not info:
        return None, "series_unavailable"
    if info.get("series") != series or fact.error == "series_changed":
        return None, "series_changed"
    if fact.status != "available" or fact.error:
        return None, fact.error or "series_unavailable"
    if (
        fact.source != series["provider"]
        or fact.currency != "USD"
        or series["unit"] != rule["condition"]["unit"]
        or fact.path != rule["condition"]["field"]
        or info.get("validity") != "valid"
        or info.get("refresh") != "ok"
        or info.get("stale") is not False
        or not info.get("session")
        or not fact.comparable
        or fact.suspended
        or type(fact.value) not in (float, int)
        or not math.isfinite(fact.value)
        or any(
            not isinstance(t, datetime) or t.tzinfo is None
            for t in (fact.as_of, fact.observed_at)
        )
    ):
        return None, "series_unavailable"
    if not fact.as_of <= fact.observed_at <= now:
        return None, "future"
    if (since and fact.observed_at < since) or (
        now - fact.as_of
    ).total_seconds() > series["max_age_seconds"]:
        return None, "stale"
    return {
        **info,
        "last": fact.value,
        "observed_at": fact.as_of.isoformat(),
        "source_time": fact.as_of.isoformat(),
        "collected_at": fact.observed_at.isoformat(),
        "source": fact.source,
        "unit": series["unit"],
    }, ""


def observe(rule: dict, snapshot, now: datetime, since=None) -> tuple[dict | None, str]:
    """Return only a verified quote. Unknown must never count as a false edge."""
    condition = rule["condition"]
    path = condition["field"]
    if "option" in rule:
        from .option_watch import observation

        return observation(rule, snapshot, now, since)
    fact = getattr(snapshot, "facts", {}).get(path)
    if not isinstance(fact, FactValue) or fact.security != path.split(".")[1]:
        return None, "quote_unavailable"
    if "series" in rule:
        return _oil_observation(rule, fact, now, since)
    if not fact.comparable:
        return None, "not_comparable"
    if fact.currency != condition["currency"]:
        return None, "currency_mismatch" if fact.currency else "quote_unavailable"
    if fact.suspended or fact.status not in ("available", "sampled"):
        return None, "quote_unavailable"
    if (
        not isinstance(fact.source, str)
        or not fact.source
        or type(fact.value) not in (float, int)
        or (type(fact.value) is float and not math.isfinite(fact.value))
        or fact.value <= 0
    ):
        return None, "quote_unavailable"
    if any(
        not isinstance(t, datetime) or t.tzinfo is None
        for t in (fact.observed_at, fact.as_of)
    ):
        return None, "missing_timestamp"
    if (
        not fact.as_of <= fact.observed_at <= now
        or now - fact.observed_at > LIVE_WINDOW
        or (since and fact.observed_at < since)
        or (fact.status == "available" and now - fact.as_of > LIVE_WINDOW)
        or (fact.status == "sampled" and rule["sampling"]["mode"] != "three_daily")
    ):
        return None, "stale_quote"
    return {
        "last": fact.value,
        "observed_at": fact.as_of.isoformat(),
        "collected_at": fact.observed_at.isoformat(),
        "source": fact.source,
        "currency": fact.currency,
    }, ""


def satisfies(rule: dict, observation: dict | None) -> bool | None:
    if observation is None:
        return None
    if "option" in rule:
        return observation["last"] == 1
    return Decimal(str(observation["last"])) <= Decimal(str(rule["condition"]["value"]))


def evaluate_line(
    store,
    db,
    trigger: dict,
    snapshot,
    now: datetime,
    batch: str,
    *,
    since=None,
    check_prices=True,
    oil_sampling=None,
) -> tuple[list, dict]:
    rule = trigger["valuation_binding"]
    owner, number = trigger["owner"], trigger["number"]
    state = store.evaluation_state(owner, number, db=db)
    result = {
        "owner": owner,
        "number": number,
        "truth": "unknown",
        "reasons": [],
        "actions_created": 0,
    }
    if rule["policy"] == "once" and state["fired_once"]:
        return [], dict(result, reasons=["consumed"])
    if now < timestamp(rule["effective_at"]) or (
        state["last_evaluated_at"] and now < timestamp(state["last_evaluated_at"])
    ):
        return [], dict(result, reasons=["out_of_order_evaluation"])
    stamp = now.isoformat()
    expired = now >= timestamp(rule["expires_at"])
    if expired:
        observation, reason = None, "expired"
    elif not check_prices:
        return [], result
    elif "series" in rule and oil_sampling and rule["sampling"] != oil_sampling:
        observation, reason = None, "sampling_changed"
    else:
        observation, reason = observe(rule, snapshot, now, since)
    if reason in ("expired", "not_comparable", "series_changed", "sampling_changed"):
        db.execute(
            "UPDATE valuation_lines SET blocked=? WHERE owner=? AND number=?",
            (reason, owner, number),
        )
        db.execute(
            "UPDATE trigger_definitions SET state='paused',revision=revision+1,"
            "updated_at=? WHERE owner=? AND number=?",
            (stamp, owner, number),
        )
        store._cancel(db, owner, number, stamp)

    previous = json.loads(state["event_state"])
    if (
        observation
        and previous.get("observed_at")
        and (timestamp(observation["observed_at"]) < timestamp(previous["observed_at"]))
    ):
        observation, reason = None, "out_of_order_quote"
    updates = {"last_evaluated_at": stamp}
    created = []
    if reason:
        result["reasons"].append(reason)
    else:
        truth = "true" if satisfies(rule, observation) else "false"
        result["truth"] = truth
        updates.update(last_truth=truth, event_state=json.dumps(observation))
        if "option" in rule and observation.get("partial_coverage"):
            result["reasons"].append("partial_coverage")
            # A miss in the observed subset cannot end a previous hit episode.
            if truth == "false":
                updates.pop("last_truth")
        if truth == "true" and state["last_truth"] != "true":
            if (
                state["last_fired_at"]
                and rule["policy"] == "edge"
                and now - timestamp(state["last_fired_at"])
                < timedelta(seconds=rule["cooldown_seconds"])
            ):
                result["reasons"].append("cooldown")
            else:
                occurrence = "valuation:" + uuid4().hex
                hit = {
                    k: rule[k]
                    for k in (
                        "identity",
                        "condition",
                        "snapshot_ref",
                        "model_basis",
                        "gaps",
                    )
                }
                hit.update(
                    rule_ref={"number": number, "revision": trigger["revision"]},
                    occurrence_id=occurrence,
                    observed=observation,
                    result_state="hit",
                )
                if "series" in rule:
                    hit.update(
                        on_hit=rule["on_hit"],
                        profile_ref=rule["profile_ref"],
                        matched_at=stamp,
                        result_state="waiting",
                    )
                context = {
                    "valuation_hit": hit,
                    "sample_batch": batch,
                    "audience_hash": rule["audience_hash"],
                    "matched_at": stamp,
                }
                created = store.record_occurrence(
                    trigger, occurrence, context, now, db=db
                )
                if created:
                    result["actions_created"] = len(created)
                    updates.update(
                        fired_once=1, last_fired_at=stamp, episode=state["episode"] + 1
                    )
    updates["diagnostic"] = json.dumps(
        dict(
            result,
            sample_batch=batch,
            observed=observation,
            previous_truth=state["last_truth"],
        )
    )
    store.record_state(owner, number, updates, db=db)
    return created, result
