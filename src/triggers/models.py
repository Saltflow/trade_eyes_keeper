"""Validated JSON contracts for persistent user triggers; no executable input."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone

from zoneinfo import ZoneInfo

ACTION_KINDS = frozenset({"daily", "brief"})
OPERATORS = frozenset(
    {
        "lt",
        "lte",
        "gt",
        "gte",
        "eq",
        "ne",
        "in",
        "not_in",
        "contains",
        "between",
        "exists",
        "truthy",
        "startswith",
        "endswith",
    }
)


def timestamp(value: object, zone: str = "Asia/Shanghai") -> datetime:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, date):
        result = datetime.fromisoformat(value.isoformat())
    elif isinstance(value, str):
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise TypeError("a date or ISO timestamp is required")
    if result.tzinfo is None:
        result = result.replace(tzinfo=ZoneInfo(zone))
    return result.astimezone(timezone.utc)


def now_utc(value: datetime | None = None) -> datetime:
    result = value or datetime.now(timezone.utc)
    if not isinstance(result, datetime) or result.tzinfo is None:
        raise ValueError("an aware evaluation timestamp is required")
    return result.astimezone(timezone.utc)


def safe_path(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise ValueError("a bounded fact path is required")
    parts = value.split(".")
    if len(parts) > 24 or any(
        not re.fullmatch(r"[\w][\w-]*|\*", part) or part.startswith("_")
        for part in parts
    ):
        raise ValueError("invalid fact path")
    return value


def _json(value: object, limit: int = 131072):
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("trigger input must be finite JSON") from exc
    if len(encoded.encode()) > limit:
        raise ValueError("trigger input is too large")
    return json.loads(encoded)


def normalize_condition(value: dict, depth: int = 0) -> dict:
    if not isinstance(value, dict) or depth > 12:
        raise ValueError("invalid or excessively nested condition")
    for key in ("all", "any"):
        if key in value:
            if (
                set(value) != {key}
                or not isinstance(value[key], list)
                or not 1 <= len(value[key]) <= 64
            ):
                raise ValueError("logical conditions require a bounded nonempty list")
            return {
                key: [normalize_condition(child, depth + 1) for child in value[key]]
            }
    if "not" in value:
        if set(value) != {"not"}:
            raise ValueError("invalid not condition")
        return {"not": normalize_condition(value["not"], depth + 1)}
    allowed = {"field", "path", "op", "value", "max_age_seconds", "quantifier"}
    if set(value) - allowed:
        raise ValueError("unknown predicate fields")
    field = safe_path(value.get("field", value.get("path")))
    operator = value.get("op", "eq")
    if operator not in OPERATORS:
        raise ValueError("unsupported predicate operator")
    if operator not in {"exists", "truthy"} and "value" not in value:
        raise ValueError("predicate value is required")
    result = {"field": field, "op": operator}
    if "value" in value:
        result["value"] = _json(value["value"])
    if operator == "between" and (
        not isinstance(result.get("value"), list) or len(result["value"]) != 2
    ):
        raise ValueError("between requires two bounds")
    if "max_age_seconds" in value:
        age = value["max_age_seconds"]
        if (
            isinstance(age, bool)
            or not isinstance(age, (int, float))
            or not 0 < age <= 366 * 86400
        ):
            raise ValueError("invalid freshness limit")
        result["max_age_seconds"] = float(age)
    quantifier = value.get("quantifier", "any")
    if quantifier not in {"any", "all"}:
        raise ValueError("invalid wildcard quantifier")
    result["quantifier"] = quantifier
    return result


def condition_summary(node: dict) -> str:
    for key, join in (("all", " 且 "), ("any", " 或 ")):
        if key in node:
            return (
                "（"
                + join.join(condition_summary(item) for item in node[key])
                + "）"
            )
    if "not" in node:
        return "非" + condition_summary(node["not"])
    path = node["field"]
    names = {
        "last": "现价",
        "ma60": "60日均线",
        "pe_ratio": "市盈率",
        "dividend_yield": "股息率",
        "roe": "ROE",
    }
    parts = path.split(".")
    field = (
        parts[1] + names.get(parts[-1], "." + parts[-1])
        if len(parts) == 3 and parts[0] in {"quotes", "stocks_data"}
        else path
    )
    op = {
        "lt": "小于",
        "lte": "不高于",
        "gt": "大于",
        "gte": "不低于",
        "eq": "等于",
        "ne": "不等于",
        "in": "属于",
        "not_in": "不属于",
        "contains": "包含",
        "between": "位于区间",
        "exists": "存在",
        "truthy": "为真",
        "startswith": "开头为",
        "endswith": "结尾为",
    }.get(node["op"], node["op"])
    value = json.dumps(node["value"], ensure_ascii=False) if "value" in node else ""
    return (field + op + value)[:350]

def clock(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[01]\d|2[0-3]):[0-5]\d", value
    ):
        raise ValueError("time must use HH:MM")
    return value


def normalize_spec(
    spec: dict, *, oil_binding: bool = False, option_binding: bool = False
) -> dict:
    if not isinstance(spec, dict) or set(spec) - {
        "label",
        "name",
        "condition",
        "schedule",
        "event",
        "actions",
        "match_policy",
        "cooldown_seconds",
    }:
        raise ValueError(
            "invalid trigger fields; owner and route come from authenticated context"
        )
    spec = _json(spec)
    label = spec.get("label", spec.get("name", "触发器"))
    if not isinstance(label, str) or not 1 <= len(label.strip()) <= 200:
        raise ValueError("a bounded trigger label is required")
    if (
        isinstance(spec.get("event"), dict)
        and spec["event"].get("kind") == "dividend.lifecycle"
    ):
        spec.setdefault("actions", [{"kind": "daily"}])
    actions = spec.get("actions")
    if not isinstance(actions, list) or not 1 <= len(actions) <= 16:
        raise ValueError("at least one bounded action is required")
    normalized_actions = []
    for action in actions:
        if not isinstance(action, dict) or set(action) - {
            "kind",
            "type",
            "payload",
        }:
            raise ValueError("invalid trigger action")
        kind = action.get("kind", action.get("type"))
        if kind not in ACTION_KINDS:
            raise ValueError("report kind must be daily or brief")
        payload = action.get("payload", {})
        if not isinstance(payload, dict):
            raise TypeError("action payload must be an object")
        normalized_actions.append({"kind": kind, "payload": _json(payload, 65536)})
    result = {
        "label": label.strip(),
        "actions": normalized_actions,
        "match_policy": spec.get("match_policy", "edge"),
    }
    if result["match_policy"] not in {"edge", "once", "level"}:
        raise ValueError("invalid match policy")
    cooldown = spec.get("cooldown_seconds", 86400)
    if (
        isinstance(cooldown, bool)
        or not isinstance(cooldown, (int, float))
        or not 1 <= cooldown <= 366 * 86400
    ):
        raise ValueError("invalid cooldown")
    result["cooldown_seconds"] = float(cooldown)
    if spec.get("condition") is not None:
        result["condition"] = normalize_condition(spec["condition"])
        if not option_binding and any(
            path.startswith("options.") for path in collect_dependencies(result)
        ):
            raise ValueError("期权条件仅可通过 valuation_trigger_preview 绑定")
        if not oil_binding and any(
            path.startswith("commodities.") for path in collect_dependencies(result)
        ):
            raise ValueError("油价仅可通过 valuation_trigger_preview 绑定")
    if spec.get("schedule") is not None:
        from .schedule import normalize_schedule

        result["schedule"] = normalize_schedule(spec["schedule"])
    if spec.get("event") is not None:
        event = spec["event"]
        if isinstance(event, dict) and event.get("kind") == "dividend.lifecycle":
            from .dividend_lifecycle import normalize_event

            normalized = normalize_event(event)
            if result["match_policy"] not in {"edge", "once"}:
                raise ValueError("dividend.lifecycle uses edge or once")
            if "condition" in result:
                raise ValueError("dividend.lifecycle cannot add a separate condition")
            if len(normalized_actions) != 1:
                raise ValueError("dividend.lifecycle uses one daily/brief action")
        else:
            if not isinstance(event, dict) or set(event) - {
                "kind",
                "symbols",
                "report_period",
                "day_offsets",
                "timezone",
                "notify_at",
                "day_after_time",
                "offset_times",
            }:
                raise ValueError("invalid announcement event rule")
            kind = event.get("kind")
            if not isinstance(kind, str) or not re.fullmatch(r"[a-zA-Z][\w.-]{0,99}", kind):
                raise ValueError("invalid event kind")
            zone = event.get("timezone", "Asia/Shanghai")
            ZoneInfo(zone)
            offsets = event.get("day_offsets", [0])
            if (
                not isinstance(offsets, list)
                or not offsets
                or any(
                    isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= 365
                    for n in offsets
                )
            ):
                raise ValueError("invalid event day offsets")
            normalized = {
                "kind": kind,
                "timezone": zone,
                "day_offsets": sorted(set(offsets)),
                "day_after_time": clock(
                    event.get("day_after_time", event.get("notify_at", "09:50"))
                ),
            }
            if "notify_at" in event:
                normalized["notify_at"] = clock(event["notify_at"])
            if "symbols" in event:
                if not isinstance(event["symbols"], list) or any(
                    not isinstance(n, str) or not n.strip() or len(n) > 64
                    for n in event["symbols"]
                ):
                    raise ValueError("invalid event symbols")
                normalized["symbols"] = sorted(
                    {
                        symbol.strip().upper().replace(".", "-")
                        for symbol in event["symbols"]
                    }
                )
            if "report_period" in event:
                if (
                    not isinstance(event["report_period"], str)
                    or not 1 <= len(event["report_period"]) <= 64
                ):
                    raise ValueError("invalid event reporting period")
                normalized["report_period"] = event["report_period"]
            overrides = event.get("offset_times", {})
            if not isinstance(overrides, dict) or any(
                not str(k).isdigit() or int(k) not in offsets for k in overrides
            ):
                raise ValueError("invalid event offset time override")
            normalized["offset_times"] = {str(k): clock(v) for k, v in overrides.items()}
            if kind == "dividend.next_payment":
                if offsets != [0] or "report_period" in event or overrides:
                    raise ValueError("next payment uses only its public payment date")
                if zone != "Asia/Shanghai":
                    raise ValueError("public payment triggers use Asia/Shanghai")
                if "condition" in result:
                    raise ValueError("next payment cannot add a separate condition")
                normalized["notify_at"] = clock(event.get("notify_at", "09:50"))
                result["match_policy"] = "once"
                if len(normalized_actions) != 1 or normalized_actions[0]["kind"] != "daily":
                    raise ValueError("next payment triggers one full daily report")
        result["event"] = normalized
    if not set(result) & {"condition", "schedule", "event"} or {
        "schedule",
        "event",
    } <= set(result):
        raise ValueError(
            "a trigger needs a condition, schedule or event; schedule and event are separate"
        )
    _json(result)
    return result


def collect_dependencies(spec: dict) -> set[str]:
    result = set()

    def visit(node):
        if not isinstance(node, dict):
            return
        if "field" in node or "path" in node:
            result.add(safe_path(node.get("field", node.get("path"))))
        for key in ("all", "any"):
            for child in node.get(key, []):
                visit(child)
        if "not" in node:
            visit(node["not"])

    visit(spec.get("condition"))
    if spec.get("event"):
        result.add("events." + spec["event"]["kind"])
        if spec["event"]["kind"] == "dividend.lifecycle":
            result.update(
                "events.dividend.lifecycle.symbols." + symbol
                for symbol in spec["event"].get("symbols", [])
            )
    return result
