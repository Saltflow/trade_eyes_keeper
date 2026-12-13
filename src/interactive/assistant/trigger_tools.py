"""Authenticated structured trigger tools.

The caller supplies the owner, reply chat, message identity and aware clock.
This module never sends messages or executes report jobs itself.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta
from pathlib import Path

from zoneinfo import ZoneInfo

from ...triggers.dividend_lifecycle import (
    DESCRIPTION,
    OVERLAP,
    STAGE_NAMES,
    event_text,
    targets,
)
from ...triggers.dividend_lifecycle import KIND as LIFECYCLE_KIND
from ...triggers.models import condition_summary

BEIJING = ZoneInfo("Asia/Shanghai")
_ACTIONS = {"preview", "create", "update", "list", "get", "pause", "resume", "remove", "catalog"}
_ROUTE_KEYS = {"owner", "chat", "chat_id", "sender", "sender_id", "route"}
_PUBLIC_FAILURE_REASONS = {
    "http_rejected",
    "http_response_uncertain",
    "http_submission_unknown",
    "http_pre_submit_failed",
    "http_acknowledgement_missing",
    "feishu_rejected",
    "provider_rejected",
    "feishu_authentication_failed",
    "feishu_authentication_unavailable",
    "delivery_failed",
    "delivery_result_unknown",
    "some_pieces_not_confirmed",
    "payload_invalid",
    "feishu_card_preparation_failed",
    "feishu_report_preparation_failed",
    "feishu_brief_preparation_failed",
    "report_data_not_ready",
    "data_not_ready",
    "notification_receipt_missing",
    "report_worker_receipt_missing",
    "report_worker_receipt_exit_mismatch",
    "trigger_revoked",
    "channel_disabled",
    "trigger_binding_invalid",
    "trigger_configuration_unavailable",
    "configuration_missing",
    "smtp_configuration_incomplete",
    "smtp_acknowledgement_missing",
    "recipient_rejected",
    "smtp_accepted",
    "smtp_rejected",
    "smtp_submission_unknown",
    "smtp_pre_submit_failed",
    "email_preparation_failed",
    "email_channel_disabled",
    "trigger_email_profile_changed",
    "trigger_telegram_profile_changed",
    "trigger_profile_changed",
    "trigger_chat_unauthorized",
}

TRIGGER_PROMPT = """
普通持久触发器使用trigger_manage；明确创建、暂停、恢复、删除直接执行，不要求多轮确认。
personal_monitor仅保留持仓事实及历史记录；普通提醒、投资条件和到期事件使用trigger_manage触发已有报告链路。
估值线只能走专用预览确认，禁止用普通规则、报告申请或命令替代。
触发通知只有这一种设计：完整报告按notification配置向全部启用渠道投递，不能创建仅会话消息的提醒，也不能让用户二选一。
报表类型只有daily、brief、optimize三种；daily/brief生效，optimize仅预留且禁止创建执行任务。
未明确报告类型的资金到期、条件或定时事件默认daily，明确要求简报时用brief；不得创建独立提醒动作。
先用catalog查询真实字段。条件支持递归all/any及field/op/value/max_age_seconds，禁止代码表达式。
数值遵循catalog.unit：percent_0_100字段的5%=5，ratio_0_1字段的5%=0.05；未知单位不能自行换算。
身份和回复位置由认证消息注入；不得在spec或payload指定owner、chat、sender或route。
价格条件使用quotes.<证券代码>.last；日报字段以catalog返回路径为准，未知字段说明缺项。
触发brief/daily时始终运行完整监控池；标的只作为条件、触发原因和高亮，不能缩成单股报告。
公开派息日事件使用dividend.next_payment，省略symbols表示当前监控池，默认北京时间09:50、once和完整daily；无需个人持仓，支持“最近一笔到公开派息日告诉我”。
“任意股票每次分红状态变化都提醒”使用dividend.lifecycle：stages默认ex_date/payment_date，edge持续，09:50，单个daily；明确简报用brief，once仅首个日期。preview查看逐标的阶段及下一预计日期，不补历史；提示派息日可能与#18重叠，不得自动修改或暂停#18。
先用data_find/data_read查询已有公开派息计划及来源，不把公开派息日说成券商实际到账；缺日期仍可保存等待数据的规则，不要求用户猜日期。
三季报事件使用announcement.q3_report、report_period=Q3、day_offsets=[0,1]，按监控池动态匹配。
到期事件缺时刻默认Asia/Shanghai 09:50，命中后生成完整日报；回执必须给出完整年月日和时区。未给年份且今年日期已过时询问年份，不偷偷跨年。
编号是持久number，不是列表行号；先list/get取得真实状态，不猜编号或他人身份。
工作日定时发简报用schedule={kind:weekly,at:"14:45",weekdays:[0,1,2,3,4]}和动作brief，at取用户要求的当地时间。改时或取消明确的定时报表可按原话中的时刻、星期和报告类型定位，多个匹配列出编号让用户选择。到点采集或查价应使用采集配置。
list只接受state；prefix只用于catalog字段前缀，不能作为触发器名称筛选。
“N秒/分钟/小时后”用schedule.after_seconds，由系统按认证消息时间计算。一次性任务保留秒。若要求“工作日定时简报，时间设为现在往后五分钟”，传schedule={kind:"weekly",weekdays:[0,1,2,3,4],after_seconds:300}；系统向上取整到当地分钟并按工作日重复。不要丢掉重复周期，也不要自行估算at。
删除区分已删除、已不存在与已提交将尽力停止；正在投递或已送达可能无法撤回，未知投递不得声称已撤回。
只依据工具成功回执声称已创建或更改；复杂自然语言应转结构化规则，缺失条件明确询问。
list/get按action_results逐动作、channels逐渠道解释状态；飞书成功不代表邮件成功。last_result只兼容最新一条，不代表其他报告无记录。报告数据未就绪与是否投递成功分别说明。
""".strip()


def trigger_tool_schema() -> list[dict]:
    """One bounded management tool; the store validates the predicate grammar."""
    text = {"type": "string", "minLength": 1, "maxLength": 200}
    return [
        {
            "type": "function",
            "function": {
                "name": "trigger_manage",
                "description": "创建和查询持久触发器，或直接暂停、恢复、批量删除；先查询真实字段catalog。",
                "parameters": {
                    "type": "object",
                    "required": ["action"],
                    "additionalProperties": False,
                    "properties": {
                        "action": {"type": "string", "enum": sorted(_ACTIONS)},
                        "number": {"type": "integer", "minimum": 1},
                        "numbers": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 100,
                            "items": {"type": "integer", "minimum": 1},
                        },
                        "state": {
                            "type": "string",
                            "enum": ["active", "paused", "done", "deleted", "all"],
                        },
                        "prefix": {
                            "type": "string",
                            "maxLength": 200,
                            "description": "仅action=catalog使用，筛选字段路径前缀；list不接受此参数。",
                        },
                        "expected_revision": {"type": "integer", "minimum": 1},
                        "changes": {
                            "type": "object",
                            "description": "先get读取当前revision，再提交spec顶层字段变更；不能改编号、身份或投递位置。",
                        },
                        "spec": {
                            "type": "object",
                            "required": ["label"],
                            "additionalProperties": False,
                            "properties": {
                                "label": text,
                                "condition": {
                                    "type": "object",
                                    "description": "安全递归谓词：all/any的子项，或field/op/value/max_age_seconds叶子；先catalog核对字段。",
                                },
                                "schedule": {
                                    "type": "object",
                                    "properties": {
                                        "kind": {
                                            "type": "string",
                                            "enum": ["dates", "daily", "weekly"],
                                        },
                                        "weekdays": {
                                            "type": "array",
                                            "items": {
                                                "type": "integer",
                                                "minimum": 0,
                                                "maximum": 6,
                                            },
                                            "description": "工作日为[0,1,2,3,4]。",
                                        },
                                        "timezone": {"type": "string"},
                                        "at": {"type": "string"},
                                        "times": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "after_seconds": {
                                            "type": "integer",
                                            "minimum": 1,
                                            "maximum": 31622400,
                                        },
                                    },
                                    "description": "一次性使用after_seconds正整数或ISO时刻at/times。循环用kind=daily或weekly、weekdays与当地HH:MM的at；用相对时间确定循环时刻时传after_seconds代替at，保留kind、weekdays。timezone默认Asia/Shanghai。",
                                },
                                "event": {
                                    "type": "object",
                                    "description": "kind为announcement.q3_report、dividend.lifecycle或dividend.next_payment；lifecycle的stages只接受ex_date/payment_date，默认两者、edge、09:50、单个daily（可brief），不接受day_offsets；next_payment仍为once和daily。省略symbols表示动态监控池。",
                                },
                                "match_policy": {
                                    "type": "string",
                                    "enum": ["edge", "once", "level"],
                                },
                                "actions": {
                                    "type": "array",
                                    "minItems": 1,
                                    "maxItems": 10,
                                    "items": {
                                        "type": "object",
                                        "required": ["kind"],
                                        "additionalProperties": False,
                                        "properties": {
                                            "kind": {
                                                "type": "string",
                                                "enum": ["daily", "brief", "optimize"],
                                                "description": "daily/brief调用现有报告链路；optimize仅预留，尚未启用。",
                                            },
                                            "payload": {
                                                "type": "object",
                                                "additionalProperties": False,
                                                "properties": {
                                                    "trigger_reason": {
                                                        "type": "string",
                                                        "minLength": 1,
                                                        "maxLength": 2000,
                                                    },
                                                    "highlight_symbols": {
                                                        "type": "array",
                                                        "maxItems": 100,
                                                        "items": {
                                                            "type": "string",
                                                            "maxLength": 20,
                                                        },
                                                    },
                                                },
                                                "description": "报告只用trigger_reason/highlight_symbols；身份及投递位置由认证会话注入。",
                                            },
                                        },
                                    },
                                },
                            },
                        },
                    },
                },
            },
        }
    ]


def _reply(status: str, message: str, data=None) -> dict:
    return {
        "handled": True,
        "status": status,
        "message": message,
        "data": {} if data is None else data,
    }


def _clock(value: datetime | None) -> datetime:
    value = value if value is not None else datetime.now(BEIJING)
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError("触发器需要带时区的认证消息时间")
    return value.astimezone(BEIJING)


def _numbers(value) -> list[int]:
    if isinstance(value, int) and not isinstance(value, bool):
        value = [value]
    if not isinstance(value, list) or not 1 <= len(value) <= 100:
        raise ValueError("请提供1至100个触发器编号")
    if any(type(item) is not int or not 1 <= item <= 2**31 - 1 for item in value):
        raise ValueError("触发器编号必须是正整数")
    return list(dict.fromkeys(value))


def _clean(value):
    if is_dataclass(value):
        value = asdict(value)
    if isinstance(value, dict):
        return {
            key: _clean(item)
            for key, item in value.items()
            if key
            not in _ROUTE_KEYS
            | {"run_id", "request_key", "action_id", "occurrence_key"}
        }
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    return value


def _untrusted_route(value, depth=0):
    if depth > 24:
        raise ValueError("规则嵌套过深，请简化规则")
    if isinstance(value, dict):
        return any(
            key in _ROUTE_KEYS or _untrusted_route(item, depth + 1)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_untrusted_route(item, depth + 1) for item in value)
    return False


def _quote_field(value):
    """Translate dotted instrument names without changing other fact paths."""
    if not isinstance(value, str):
        return value
    match = re.fullmatch(
        r"quotes\.([A-Za-z][A-Za-z0-9-]*(?:\.[A-Za-z0-9-]+)+)\."
        r"(last|open|high|low|prev_close|change_pct|fresh)",
        value,
    )
    if not match:
        return value
    from ...triggers.facts import _symbol

    return f"quotes.{_symbol(match.group(1))}.{match.group(2)}"


def _normalize_quote_conditions(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"field", "path"}:
                value[key] = _quote_field(child)
            elif key in {"all", "any", "not"}:
                _normalize_quote_conditions(child)
    elif isinstance(value, list):
        for child in value:
            _normalize_quote_conditions(child)


def _chinese_number(value: str) -> int:
    if value.isascii() and value.isdigit():
        return int(value)
    digits = {char: index for index, char in enumerate("零一二三四五六七八九")}
    digits.update({"〇": 0, "两": 2})
    if "廿" in value:
        return 20 + (digits[value[-1]] if len(value) > 1 else 0)
    if "卅" in value:
        return 30 + (digits[value[-1]] if len(value) > 1 else 0)
    if "十" in value:
        left, right = value.split("十")
        return (digits[left] if left else 1) * 10 + (digits[right] if right else 0)
    return int("".join(str(digits[char]) for char in value))


class TriggerTools:
    """Bind every store operation to trusted message identity, never tool args."""

    def __init__(
        self,
        store,
        owner: str,
        chat: str,
        *,
        message_id: str = "",
        now: datetime | None = None,
        catalog=None,
        lifecycle_snapshot=None,
        lifecycle_provider=None,
    ):
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("authenticated trigger owner is required")
        if not isinstance(chat, str) or not chat.strip():
            raise ValueError("authenticated trigger chat is required")
        self.store, self.owner, self.chat = store, owner, chat
        self.message_id, self.now, self.catalog = message_id, now, catalog
        self.lifecycle_snapshot = lifecycle_snapshot
        self.lifecycle_provider = lifecycle_provider

    def resolve_report_time(self, text: str, action: str, arguments: dict) -> dict:
        """Resolve an unnumbered operation solely from an explicit user command."""
        text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).rstrip("。！!")
        target = (
            r"(?:每个|每逢)?(?P<days>工作日|周一至周五|周一到周五|每天|每日|每?周[一二三四五六日天])?"
            r"(?P<at>(?:[01]?\d|2[0-3]):[0-5]\d)(?:的|发送的|发的)?(?P<kind>简报|日报)"
        )
        if action == "remove":
            pattern = r"(?:请)?(?:取消|删除|移除)" + target
        elif action == "update":
            pattern = (
                r"(?:请)?(?:把|将)?"
                + target
                + r"(?:改到|改成|调整到|移到|改为)(?P<new>(?:[01]?\d|2[0-3]):[0-5]\d)"
            )
        else:
            raise ValueError("按时刻定位只支持修改或删除定时报告")
        command = re.fullmatch(pattern, text)
        if not command:
            raise ValueError("请明确提供定时报告的时间、类型或触发器编号")
        day = command["days"]
        days = None
        if day in ("工作日", "周一至周五", "周一到周五"):
            days = list(range(5))
        elif day in ("每天", "每日"):
            days = list(range(7))
        elif day:
            days = ["一二三四五六日".index(day[-1].replace("天", "日"))]
        at = command["at"].zfill(5)
        kind = "brief" if command["kind"] == "简报" else "daily"
        candidates = []
        for row in self.store.list(self.owner, include_inactive=True):
            spec = row["spec"]
            schedule = spec.get("schedule", {})
            if (
                row["state"] in {"active", "paused"}
                and not ({"condition", "event"} & spec.keys())
                and schedule.get("kind") in {"daily", "weekly"}
                and schedule["timezone"] == "Asia/Shanghai"
                and schedule["at"] == at
                and (days is None or schedule["weekdays"] == days)
                and len(spec["actions"]) == 1
                and spec["actions"][0]["kind"] == kind
                and spec["actions"][0]["payload"].get("chat_id") == self.chat
            ):
                candidates.append(row)
        if not candidates:
            raise ValueError("当前会话没有符合该时刻的定时报告")
        if len(candidates) > 1:
            choices = "、".join(
                f"#{row['number']} {row['label']}" for row in candidates
            )
            raise ValueError(f"匹配到多个定时报告，请选择编号：{choices}")
        row = candidates[0]
        supplied = arguments.get("numbers", [arguments.get("number", row["number"])])
        if supplied != [row["number"]] or (
            "expected_revision" in arguments
            and arguments["expected_revision"] != row["revision"]
        ):
            raise ValueError("所选编号或版本与当前会话的时刻不符，请重新查询")
        resolved = {
            "action": action,
            "number": row["number"],
            "expected_revision": row["revision"],
        }
        if action == "update":
            resolved["changes"] = {
                "schedule": {**row["spec"]["schedule"], "at": command["new"].zfill(5)}
            }
        return resolved

    def _catalog(self):
        if self.catalog is None:
            from ...triggers.catalog import build_report_field_catalog

            self.catalog = build_report_field_catalog()
        return self.catalog

    def _check_fields(self, predicate, depth=0):
        if depth > 16:
            raise ValueError("条件组合过深，请简化规则")
        if not isinstance(predicate, dict):
            raise TypeError("条件必须是all/any组合或field/op/value对象")
        for key in ("all", "any"):
            if key in predicate:
                if (
                    not isinstance(predicate[key], list)
                    or not 1 <= len(predicate[key]) <= 100
                ):
                    raise ValueError(f"{key}需要非空条件列表")
                for child in predicate[key]:
                    self._check_fields(child, depth + 1)
        if "field" in predicate and self._catalog().resolve(predicate["field"]) is None:
            raise ValueError(
                "未知日报/行情字段：" + str(predicate["field"]) + "；请先查询catalog"
            )
        if "not" in predicate:
            self._check_fields(predicate["not"], depth + 1)

    def _create(self, spec: dict, now: datetime, message_id: str) -> dict:
        if not isinstance(spec, dict) or _untrusted_route(spec):
            raise ValueError("规则不能指定owner/chat/sender/route；使用当前认证会话")
        if not message_id:
            raise ValueError("当前消息缺少可验证上下文，未创建触发器")
        value = self._prepare(spec, now)
        raw = json.dumps(
            spec,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        key = hashlib.sha256(
            (self.owner + "\0" + message_id + "\0" + raw).encode()
        ).hexdigest()
        created = self.store.create(self.owner, value, request_key=key, now=now)
        reply = self._saved_reply("created", created, now)
        if created["request_key"] != key and value.get("schedule", {}).get("kind") in {
            "daily",
            "weekly",
        }:
            reply["message"] = "已复用现有定时报告。" + reply["message"]
        return reply

    def _prepare(self, spec: dict, now: datetime) -> dict:
        if not isinstance(spec, dict) or _untrusted_route(spec):
            raise ValueError("规则不能指定owner/chat/sender/route；使用当前认证会话")
        value = deepcopy(spec)
        schedule = value.get("schedule")
        if isinstance(schedule, dict) and "after_seconds" in schedule:
            seconds = schedule.pop("after_seconds")
            if {"times", "at"} & schedule.keys():
                raise ValueError("after_seconds不能与绝对时刻at/times混用")
            if type(seconds) is not int or not 1 <= seconds <= 366 * 86400:
                raise ValueError("after_seconds需要1至31622400的整数秒数")
            target = now + timedelta(seconds=seconds)
            if schedule.get("kind") in {"daily", "weekly"}:
                zone = ZoneInfo(schedule.get("timezone", "Asia/Shanghai"))
                if target.second or target.microsecond:
                    target = target.replace(second=0, microsecond=0) + timedelta(
                        minutes=1
                    )
                local = target.astimezone(zone)
                if local.date() > now.astimezone(zone).date():
                    from ...triggers.models import timestamp

                    start = schedule.get("start_date", local.date())
                    schedule["start_date"] = max(
                        local.date(), timestamp(start, zone.key).astimezone(zone).date()
                    ).isoformat()
                schedule["at"] = local.strftime("%H:%M")
            else:
                if schedule.get("kind", "dates") != "dates" or set(schedule) - {
                    "kind",
                    "timezone",
                    "window_seconds",
                }:
                    raise ValueError("重复周期或星期需同时指定kind=daily或weekly")
                schedule["at"] = target.isoformat()
        if (
            isinstance(value.get("event"), dict)
            and value["event"].get("kind") == LIFECYCLE_KIND
        ):
            value.setdefault("actions", [{"kind": "daily"}])
        actions = value.get("actions")
        if not isinstance(actions, list) or not 1 <= len(actions) <= 10:
            raise ValueError("请提供1至10个daily或brief报告动作；optimize仅预留")
        for action in actions:
            if not isinstance(action, dict) or set(action) - {"kind", "payload"}:
                raise ValueError("动作仅允许kind和payload")
            if action.get("kind") == "optimize":
                raise ValueError("optimize仅预留，尚未启用；当前只能创建daily或brief")
            if action.get("kind") not in {"brief", "daily"}:
                raise ValueError("动作必须是daily或brief；optimize仅预留")
            payload = action.setdefault("payload", {})
            if not isinstance(payload, dict):
                raise TypeError("动作payload必须是对象")
            allowed = {"trigger_reason", "highlight_symbols"}
            if set(payload) - allowed:
                raise ValueError(
                    "动作payload仅允许trigger_reason/highlight_symbols；报告使用完整监控池"
                )
            for key in ("trigger_reason",):
                if key in payload and (
                    not isinstance(payload[key], str)
                    or not 1 <= len(payload[key]) <= 2000
                ):
                    raise ValueError(f"{key}需要1至2000字的文本")
            highlights = payload.get("highlight_symbols", [])
            if (
                not isinstance(highlights, list)
                or len(highlights) > 100
                or any(
                    not isinstance(code, str)
                    or not re.fullmatch(r"[A-Za-z0-9.^_-]{1,20}", code)
                    for code in highlights
                )
            ):
                raise ValueError("highlight_symbols需要证券代码列表")
            payload.setdefault("trigger_reason", str(value.get("label", "")))
            payload["chat_id"] = self.chat
        from ...triggers.models import normalize_spec

        _normalize_quote_conditions(value.get("condition"))
        value = normalize_spec(value)
        if "condition" in value:
            self._check_fields(value["condition"])
        if (
            "event" in value
            and self._catalog().resolve("events." + value["event"]["kind"]) is None
        ):
            raise ValueError("未知业务事件种类；请先查询catalog")
        return value

    def _lifecycle_preview(self, spec, now, state=None, *, fetch=True):
        snapshot = self.lifecycle_snapshot
        error = None
        if fetch and self.lifecycle_provider is not None:
            try:
                snapshot = self.lifecycle_provider(spec, now)
            except Exception as exc:  # noqa: BLE001 - read failure is preview evidence
                error = type(exc).__name__
        target, occurrences = targets(spec["event"], state or {}, snapshot, now)
        if state and state.get("fired_once"):
            last_day = (
                datetime.fromisoformat(state["last_fired_at"])
                .astimezone(BEIJING)
                .date()
                .isoformat()
            )
            occurrences = [o for o in occurrences if o["context"]["date"] != last_day]
            if spec["match_policy"] == "once":
                occurrences = []
        policy = (
            "持续，每个日期仅一次"
            if spec["match_policy"] == "edge"
            else "仅首个日期一次"
        )
        next_date = occurrences[0]["context"]["date"] if occurrences else None
        message = (
            f"{DESCRIPTION}；{policy}；{spec['event']['notify_at']}（Asia/Shanghai）；"
            "当天所有标的/阶段合并一份完整报告；不补历史。" + OVERLAP
        )
        message += "\n下一预计日期：" + (next_date or "缺少可核实日期，等待数据")
        schedule_preview = []
        for code in target["monitored_symbols"]:
            for stage in spec["event"]["stages"]:
                dates = [
                    row["date"]
                    for occurrence in occurrences
                    for row in occurrence["context"]["events"]
                    if row["code"] == code and row["stage"] == stage
                ]
                expected = min(dates, default=None)
                schedule_preview.append(
                    {
                        "code": code,
                        "stage": stage,
                        "next_date": expected,
                    }
                )
                if expected is None:
                    message += (
                        f"\n{code} {STAGE_NAMES[stage]}：暂无未来有效日期（不补历史）"
                    )
        message += "".join("\n" + event_text(row) for row in target["events"])
        return message, {
            "spec": spec,
            "events": target["events"],
            "next_date": next_date,
            "schedule_preview": schedule_preview,
            "overlap_warning": OVERLAP,
            "source_error": error,
        }

    def _saved_reply(self, status, created, now):
        value = created["spec"]
        number = created["number"]
        label = created.get("label", value.get("label", ""))
        schedule = value.get("schedule", {})
        when = ""
        if schedule.get("kind") == "dates":
            dates = [
                datetime.fromisoformat(moment)
                .astimezone(BEIJING)
                .strftime("%Y年%m月%d日 %H:%M:%S")
                for moment in schedule["times"]
            ]
            when = "，时间为" + "、".join(dates) + "（Asia/Shanghai）"
        elif schedule:
            days = (
                "每天"
                if schedule.get("weekdays") == list(range(7))
                else "每周"
                + "、".join("一二三四五六日"[day] for day in schedule["weekdays"])
            )
            when = f"，{days}{schedule['at']}（{schedule['timezone']}）"
        event = value.get("event", {})
        if event.get("kind") == "announcement.q3_report":
            period = event.get("report_period", "Q3")
            season = (
                f"{period[:4]}年三季报"
                if re.fullmatch(r"\d{4}Q3", period)
                else "每年三季报"
            )
            moments = []
            for offset in event["day_offsets"]:
                stamp = event.get("offset_times", {}).get(str(offset))
                if offset == 0:
                    stamp = stamp or event.get("notify_at")
                    moments.append("当天" + stamp if stamp else "确认后当天立即")
                else:
                    day = "次日" if offset == 1 else f"第{offset}天"
                    moments.append(day + (stamp or event["day_after_time"]))
            when += (
                f"，{season}披露"
                + "发送、".join(moments)
                + f"发送（{event['timezone']}，含周末）"
            )
        if event.get("kind") == "dividend.next_payment":
            when += (
                f"，监控范围内下一次公开派息日 {event['notify_at']}"
                "（Asia/Shanghai）触发一次完整日报；尚无有效日期时等待数据，"
                "不代表券商账户实际到账"
            )
        if event.get("kind") == LIFECYCLE_KIND:
            message, _ = self._lifecycle_preview(value, now)
            when += "，" + message
        if "condition" in value:
            when += "，条件为" + condition_summary(value["condition"])
        if schedule and created["state"] == "active":
            from ...triggers.schedule import next_due

            due = next_due(schedule, now)
            if due:
                when += "，下次 " + due.astimezone(ZoneInfo(schedule["timezone"])).isoformat()
        return _reply(
            status,
            f"已保存触发器 {number}：{label}{when}。",
            {"trigger": _clean(created)},
        )

    @staticmethod
    def _editable_spec(record):
        """Strip injected routes only; comparison values are business data."""
        spec = deepcopy(record["spec"])
        for action in spec["actions"]:
            for key in _ROUTE_KEYS:
                action.get("payload", {}).pop(key, None)
        return spec

    def _execution_result(self, action):
        """Read the shared run without creating stores, reconciling or waking jobs."""
        if not action.get("run_id"):
            return {}
        if action["kind"] not in {"daily", "brief"}:
            return {}
        expected = "reports." + action["kind"]
        try:
            uri = Path(self.store.path).resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                db.row_factory = sqlite3.Row
                row = db.execute(
                    "SELECT status,stage,result,reason FROM execution_runs WHERE id=? AND job_id=?",
                    (action["run_id"], expected),
                ).fetchone()
            if row is None:
                return {}
            result = dict(row)
            result["result"] = json.loads(result["result"] or "{}")
            if not isinstance(result["result"], dict):
                result["result"] = {}
            return result
        except (OSError, sqlite3.Error, ValueError, TypeError):
            return {}

    @staticmethod
    def _safe_delivery_diagnostics(value):
        public = []
        pending = [value]
        for _ in range(256):
            if not pending:
                break
            item = pending.pop()
            if isinstance(item, list):
                pending.extend(item[:100])
            elif isinstance(item, dict):
                for key, child in item.items():
                    if (
                        key in {"http_status", "code", "provider_code", "smtp_code"}
                        and type(child) is int
                    ):
                        prefix = {"http_status": "HTTP ", "smtp_code": "SMTP "}.get(
                            key, "平台code="
                        )
                        public.append(prefix + str(child))
                    elif key == "reason" and isinstance(child, str):
                        public.extend(
                            part
                            for part in child.split(":")
                            if part in _PUBLIC_FAILURE_REASONS
                        )
                    elif isinstance(child, (dict, list)):
                        pending.append(child)
        return list(dict.fromkeys(public))[:12]

    @classmethod
    def _channel_results(cls, deliveries, kind):
        """Expose channel acknowledgements, never recipients or raw SMTP text."""
        channels = {}
        if not isinstance(deliveries, dict):
            return channels
        for name in ("email", "feishu", "telegram"):
            receipt = deliveries.get(name)
            if not isinstance(receipt, dict):
                continue
            status = receipt.get("status", "unknown")
            piece_states = {
                item.get("status")
                for item in receipt.get("pieces", [])
                if isinstance(item, dict)
            }
            if status == "sent":
                message = "已发送（SMTP已接收）" if name == "email" else "已送达"
            elif status == "failed":
                message = "失败"
            elif status == "skipped":
                message = "未发送"
            elif status == "not_requested":
                message = "未请求"
            elif (
                status == "partial"
                and "failed" in piece_states
                and not piece_states & {"unknown", "partial"}
            ):
                status, message = (
                    "failed",
                    "部分发送，其他发送失败"
                    if name == "email"
                    else "部分送达，其他发送失败",
                )
            else:
                status, message = (
                    "unknown",
                    "部分发送，其他结果不明" if "sent" in piece_states else "结果不明",
                )
            diagnostics = cls._safe_delivery_diagnostics(receipt)
            if name == "email" and status != "sent":
                causes = {
                    "smtp_configuration_incomplete": "邮件配置未就绪",
                    "smtp_acknowledgement_missing": "缺少服务器确认",
                    "recipient_rejected": "服务器拒绝部分收件地址",
                    "smtp_rejected": "邮件服务器拒绝",
                    "smtp_submission_unknown": "提交后确认不明",
                    "smtp_pre_submit_failed": "提交前失败",
                    "email_preparation_failed": "邮件生成失败",
                    "email_channel_disabled": "邮件渠道已停用",
                    "trigger_email_unauthorized": "此会话未获邮件路由授权",
                    "trigger_email_profile_changed": "邮件配置已更改",
                    "trigger_revoked": "触发器已撤销或变更",
                    "trigger_configuration_unavailable": "发送配置暂不可核对",
                    "trigger_chat_unauthorized": "此会话无投递权限",
                }
                notes = list(
                    dict.fromkeys(
                        causes[code] for code in diagnostics if code in causes
                    )
                )
                if notes:
                    message += "：" + "、".join(notes)
            display = sorted(
                (
                    item
                    for item in diagnostics
                    if item.startswith(("HTTP ", "SMTP ", "平台code="))
                ),
                key=lambda item: (not item.startswith("HTTP "), item),
            )
            if display:
                message += "（" + "，".join(display) + "）"
            channels[name] = {
                "status": status,
                "message": message,
                "diagnostics": diagnostics,
            }
        if kind in {"brief", "daily"} and channels and "email" not in channels:
            channels["email"] = {
                "status": "not_requested",
                "message": "未请求",
                "diagnostics": [],
            }
        return channels

    def _action_result(self, action, index, kind):
        if action is None:
            return {
                "action_index": index,
                "kind": kind,
                "status": "not_triggered",
                "message": "尚未触发",
                "diagnostics": [],
                "channels": {},
            }
        run = self._execution_result(action)
        state = action["state"]
        result = run.get("result") or action.get("result") or {}
        run_status = run.get("status")
        deliveries = result.get("deliveries")
        channels = self._channel_results(deliveries, kind)
        terminal = {
            "succeeded",
            "failed",
            "unknown",
            "partial",
            "cancelled",
            "skipped",
            "interrupted",
            "expired",
        }
        if run_status == "queued" and state == "submitted":
            status, message = "queued", "排队中"
        elif run_status == "running" and state == "submitted":
            stage = run.get("stage", "")
            if stage in {
                "brief_notifications",
                "daily_notifications",
            }:
                status, message = "delivering", "正在投递"
            else:
                status, message = "generating", "正在生成"
        elif channels:
            requested = {
                name: item
                for name, item in channels.items()
                if item["status"] != "not_requested"
            }
            statuses = {item["status"] for item in requested.values()}
            if statuses == {"sent"}:
                status = "sent"
            elif "unknown" in statuses:
                status = "unknown"
            elif "sent" in statuses:
                status = "partial"
            elif "failed" in statuses:
                status = "failed"
            else:
                status = "skipped"
            if len(requested) == 1:
                message = next(iter(requested.values()))["message"]
                if len(channels) != len(requested):
                    message += "；邮件未请求"
            else:
                names = {"email": "邮件", "feishu": "飞书", "telegram": "Telegram"}
                message = "；".join(
                    names[name] + "：" + item["message"]
                    for name, item in channels.items()
                )
        elif state == "pending":
            status, message = "pending", "待发送"
        elif state == "submitting":
            status, message = "submitting", "正在提交"
        elif state == "submitted" and run_status not in terminal:
            status, message = "submitted", "已提交，等待执行状态回执"
        else:
            outcome = run_status if run_status in terminal else state
            status, message = {
                "failed": ("failed", "失败"),
                "uncertain": ("unknown", "结果不明"),
                "unknown": ("unknown", "结果不明"),
                "partial": ("unknown", "结果不明"),
                "cancelled": ("cancelled", "已取消"),
                "skipped": ("cancelled", "已取消"),
                "expired": ("failed", "执行已过期"),
                "interrupted": ("unknown", "执行中断，结果待核实"),
            }.get(outcome, ("completed", "已完成，缺少明确投递回执"))
        diagnostics = self._safe_delivery_diagnostics(
            {
                "reason": action.get("reason"),
                "result": result,
                "run_reason": {"reason": run.get("reason")},
            }
        )
        if "report_data_not_ready" in diagnostics or "data_not_ready" in diagnostics:
            message += "；报告数据未就绪"
        display = [
            item
            for item in diagnostics
            if item.startswith(("HTTP ", "SMTP ", "平台code="))
        ]
        display.sort(key=lambda item: (not item.startswith("HTTP "), item))
        if display and not channels:
            message += "（" + "，".join(display) + "）"
        return {
            "action_index": index,
            "kind": kind,
            "status": status,
            "message": message,
            "diagnostics": diagnostics,
            "channels": channels,
            "updated_at": action.get("updated_at"),
        }

    def _action_results(self, record):
        rows = self.store.actions(self.owner, record["number"])
        latest = {}
        for action in rows:
            index = action["action_index"]
            if (
                not 0 <= index < len(record["spec"]["actions"])
                or action["kind"] != record["spec"]["actions"][index]["kind"]
            ):
                continue
            key = (action["created_at"], action["updated_at"], action["id"])
            if index not in latest or key > latest[index][0]:
                latest[index] = (key, action)
        return [
            self._action_result(latest.get(index, (None, None))[1], index, spec["kind"])
            for index, spec in enumerate(record["spec"]["actions"])
        ]

    def _describe(self, record, now, detail=False):
        from ...triggers.schedule import next_due

        spec = record["spec"]
        state = {
            "active": "生效中",
            "paused": "已暂停",
            "done": "已结束",
            "deleted": "已删除",
        }.get(record["state"], "状态待核实")
        summary = []
        if "condition" in spec:
            summary.append(condition_summary(spec["condition"]))
        schedule = spec.get("schedule")
        next_label = "条件命中时发送"
        if schedule:
            zone = ZoneInfo(schedule["timezone"])
            if schedule["kind"] == "dates":
                summary.append(
                    "、".join(
                        datetime.fromisoformat(value)
                        .astimezone(zone)
                        .strftime("%Y年%m月%d日 %H:%M:%S")
                        for value in schedule["times"]
                    )
                    + f"（{zone.key}）"
                )
            else:
                days = (
                    "每天"
                    if schedule["weekdays"] == list(range(7))
                    else "每周"
                    + "、".join("一二三四五六日"[day] for day in schedule["weekdays"])
                )
                summary.append(days + schedule["at"] + f"（{zone.key}）")
            due = next_due(schedule, now)
            next_label = (
                due.astimezone(zone).strftime("%Y年%m月%d日 %H:%M:%S") + f"（{zone.key}）"
                if due
                else "暂无后续时刻，等待本次执行结果"
            )
        if "event" in spec and spec["event"]["kind"] != LIFECYCLE_KIND:
            event = spec["event"]
            period = event.get("report_period", "Q3")
            name = "每年三季报" if period == "Q3" else period + "报告"
            offsets = []
            for offset in event["day_offsets"]:
                clock = event.get("offset_times", {}).get(str(offset))
                offsets.append(
                    ("当天" + (clock or event.get("notify_at", "立即")))
                    if offset == 0
                    else ("次日" if offset == 1 else f"第{offset}天")
                    + (clock or event["day_after_time"])
                )
            summary.append(
                name + "披露" + "及".join(offsets) + f"（{event['timezone']}，含周末）"
            )
            next_label = "等待符合规则的正式公告；按原披露日计算"
        if spec.get("event", {}).get("kind") == "dividend.next_payment":
            event = spec["event"]
            summary[-1] = (
                f"下一次公开派息日 {event['notify_at']}（Asia/Shanghai），同日合并一次完整日报"
            )
            evaluation = self.store.evaluation_state(self.owner, record["number"])
            target = json.loads(evaluation.get("event_state") or "{}")
            next_label = (
                target["payment_date"] + " " + event["notify_at"] + "（Asia/Shanghai）"
                if target.get("payment_date")
                else "等待公开派息日期，尚未排定时间"
            )
            if target.get("status") == "missed":
                next_label = "已错过派息日，不跨日补发"
        if spec.get("event", {}).get("kind") == LIFECYCLE_KIND:
            evaluation = self.store.evaluation_state(self.owner, record["number"])
            message, preview = self._lifecycle_preview(spec, now, evaluation, fetch=False)
            summary.append(message)
            next_label = preview["next_date"] or "等待公开除权/派息日期"
        if record["state"] != "active" and not (
            spec.get("event", {}).get("kind") == "dividend.next_payment"
            and target.get("status") == "missed"
        ):
            next_label = "已停止后续触发"
        kinds = {
            "brief": "简报（完整监控池）",
            "daily": "日报（完整监控池）",
            "optimize": "优化报告（预留，未启用）",
        }
        actions = "、".join(
            kinds.get(item["kind"], "历史动作（不再执行）") for item in spec["actions"]
        )
        evaluation = self.store.evaluation_state(self.owner, record["number"])
        try:
            diagnostic = json.loads(evaluation.get("diagnostic", "{}"))
        except (TypeError, ValueError):
            diagnostic = {}
        truth = diagnostic.get("truth", "unknown")
        latest = record.get("last_result")
        action_results = self._action_results(record)
        if len(action_results) == 1:
            recent = action_results[0]["message"]
            if (
                sum(
                    item["status"] != "not_requested"
                    for item in action_results[0]["channels"].values()
                )
                <= 1
            ):
                recent = recent.replace("已送达", "已发送", 1)
        else:
            names = {"brief": "简报", "daily": "日报", "optimize": "优化报告（预留）"}
            parts = []
            for item in action_results:
                name = names.get(item["kind"], "历史动作")
                if sum(other["kind"] == item["kind"] for other in action_results) > 1:
                    name += f"（动作{item['action_index'] + 1}）"
                parts.append(name + "：" + item["message"])
            recent = "；".join(parts)
        readiness = {
            "true": "最近条件核验满足",
            "false": "最近条件核验未满足",
            "unknown": "等待数据，未知不视为条件未满足",
        }.get(truth, "等待数据")
        if "condition" not in spec:
            readiness = (
                "等待符合规则的公告证据" if "event" in spec else "按计划等待执行"
            )
        if spec.get("event", {}).get("kind") == "dividend.next_payment":
            readiness = "仅公开派息计划，不代表券商实际到账"
        if spec.get("event", {}).get("kind") == LIFECYCLE_KIND:
            readiness = DESCRIPTION
        message = f"{record['number']}. {record['label']}【{state}】\n条件/计划：{'；'.join(summary)}\n动作：{actions}\n下一次：{next_label}\n最近结果：{recent}；{readiness}"
        data = _clean(record)
        if binding := record.get("valuation_binding"):
            message += f"\n估值规则组 {binding['group_id']}（仅通过估值预览修改）"
            if hit := binding.get("hit"):
                message += (
                    f"\n油价已命中 {hit['observed']['last']} USD/bbl，估值 {hit['result_state']} "
                    f"{hit.get('failure','')}，job_id {hit.get('evaluation_job_id','—')}"
                )
                if (latest or {}).get("reason"):
                    message += f"\n报告回执 {latest['reason']}"
            if job := binding["snapshot_ref"].get("job_id"):
                message += f"\n估值任务 job_id {job}"
            if binding.get("blocked"):
                message += "\n已过期或价格不可比，须重新预览续期。"
            elif "cooldown" in diagnostic.get("reasons", []):
                message += "\n冷却期内重入，已抑制本次发送。须离开后重新进入。"
            elif evaluation.get("fired_once") and spec["match_policy"] == "once":
                message += "\n一次规则已消费，不会重复触发。"
            if fired := evaluation.get("last_fired_at"):
                message += f"\n最近命中 {fired}"
            if run := (latest or {}).get("run_id"):
                message += f"\n报告 run_id {run}"
                data["valuation_binding"]["run_id"] = run
        data["next_execution"] = next_label
        data["action_results"] = action_results
        data["last_result"] = (
            {
                key: latest[key]
                for key in ("state", "kind", "updated_at")
                if key in latest
            }
            if latest
            else None
        )
        data["evaluation"] = {
            "truth": truth,
            "last_evaluated_at": evaluation.get("last_evaluated_at"),
            "last_fired_at": evaluation.get("last_fired_at"),
            "collection_slot": diagnostic.get("collection_slot"),
            "quote_samples": diagnostic.get("quote_samples", {}),
        }
        if diagnostic.get("collection_slot"):
            message += f"\n最近采集时段：{diagnostic['collection_slot']}"
        for path, sample in diagnostic.get("quote_samples", {}).items():
            message += (
                f"\n采样报价：{path}={sample['value']}；"
                f"源时间 {sample['source_time']}；采集时间 {sample['collected_at']}"
                "（延迟报价，非实时）"
            )
        if detail:
            notes = []
            labels = {
                "stale": "源数据已过期",
                "future_observation": "源数据时点在未来",
                "missing_timestamp": "缺少源时间",
                "invalid_timestamp": "源时间无效",
                "incompatible_value": "字段值无法比较",
                "unavailable": "字段暂无数据",
            }
            for reason in diagnostic.get("reasons", [])[:10]:
                path, _, code = str(reason).rpartition(":")
                if self._catalog().resolve(path) is not None:
                    notes.append(path + "：" + labels.get(code, "数据尚未就绪"))
            if notes:
                message += "\n诊断：" + "；".join(notes)
            message += "\n规则版本：" + str(record["revision"])
            data["evaluation"]["notes"] = notes
        return message, data

    def execute(
        self, action, args: dict | None = None, *, now=None, message_id=None
    ) -> dict:
        """Accept execute(args), execute('create', args), or a tool-name dispatch."""
        try:
            if isinstance(action, dict):
                params = dict(action)
                action = params.pop("action", None)
            else:
                params = dict(args or {})
                if action == "trigger_manage":
                    action = params.pop("action", None)
            if action not in _ACTIONS:
                raise ValueError(
                    "未知触发器操作；可用create/update/list/get/pause/resume/remove/catalog"
                )
            allowed = {
                "preview": {"spec"},
                "create": {"spec"},
                "list": {"state"},
                "get": {"number"},
                "update": {"number", "changes", "expected_revision"},
                "pause": {"number", "numbers"},
                "resume": {"number", "numbers"},
                "remove": {"number", "numbers", "expected_revision"},
                "catalog": {"prefix"},
            }[action]
            if set(params) - allowed:
                raise ValueError(
                    f"{action}仅允许参数：{','.join(sorted(allowed))}；"
                    "prefix仅用于catalog。身份和会话不可通过工具指定"
                )
            if action == "preview":
                stamp = _clock(now or self.now)
                spec = self._prepare(params.get("spec"), stamp)
                if spec.get("event", {}).get("kind") != LIFECYCLE_KIND:
                    raise ValueError("preview目前仅支持dividend.lifecycle")
                message, data = self._lifecycle_preview(spec, stamp)
                return _reply("preview", "仅预览，尚未创建。\n" + message, _clean(data))
            if action == "create":
                return self._create(
                    params.get("spec"),
                    _clock(now or self.now),
                    self.message_id if message_id is None else message_id,
                )
            if action == "update":
                number = _numbers(params.get("number"))[0]
                revision, changes = (
                    params.get("expected_revision"),
                    params.get("changes"),
                )
                if type(revision) is not int or revision < 1:
                    raise ValueError(
                        "修改需要get返回的expected_revision，避免覆盖并发修改"
                    )
                if (
                    not isinstance(changes, dict)
                    or not changes
                    or _untrusted_route(changes)
                ):
                    raise ValueError(
                        "changes需要非空规则字段对象，不能指定身份或投递位置"
                    )
                if set(changes) - {
                    "label",
                    "condition",
                    "schedule",
                    "event",
                    "actions",
                    "match_policy",
                    "cooldown_seconds",
                }:
                    raise ValueError("changes只允许修改公开规则字段")
                record = self.store.get(self.owner, number)
                if record is None or record["state"] == "deleted":
                    return _reply("not_found", f"触发器 {number} 不存在。")
                if record.get("valuation_binding"):
                    raise ValueError("估值规则仅允许通过估值预览确认修改")
                value = self._prepare(
                    {**self._editable_spec(record), **changes}, _clock(now or self.now)
                )
                # Pass only requested fields. A full normalized spec would
                # re-open a done schedule or move its route on a label edit.
                patch = {key: value.get(key) for key in changes}
                changed = self.store.update(
                    self.owner,
                    number,
                    patch,
                    expected_revision=revision,
                    now=_clock(now or self.now),
                )
                return self._saved_reply("updated", changed, _clock(now or self.now))
            if action == "catalog":
                catalog = self._catalog()
                described = catalog.describe_fields()
                prefix = params.get("prefix", "")
                if not isinstance(prefix, str):
                    raise ValueError("字段prefix需要文本")
                described = [
                    item for item in described if item["path"].startswith(prefix)
                ]
                return _reply(
                    "ok",
                    "可用触发字段如下；未知字段不能假装已创建。",
                    {"catalog": _clean(described)},
                )
            if action == "list":
                state = params.get("state", "active")
                if state not in {"active", "paused", "done", "deleted", "all"}:
                    raise ValueError("状态应为active、paused、done、deleted或all")
                records = self.store.list(
                    self.owner, include_inactive=state != "active"
                )
                records = [
                    record
                    for record in records
                    if (state == "all" or record["state"] == state)
                    and self._visible(record)
                ]
                records = sorted(records, key=lambda record: record["number"])
                descriptions = [
                    self._describe(record, _clock(now or self.now))
                    for record in records
                ]
                message = (
                    "暂无符合条件的触发器。"
                    if not descriptions
                    else "触发器（编号固定）：\n"
                    + "\n\n".join(item[0] for item in descriptions)
                )
                return _reply(
                    "ok",
                    message,
                    {"triggers": [item[1] for item in descriptions], "state": state},
                )
            if action == "get":
                number = _numbers(params.get("number"))[0]
                record = self.store.get(self.owner, number)
                if record is None or not self._visible(record):
                    return _reply("not_found", f"触发器 {number} 不存在。")
                message, described = self._describe(
                    record, _clock(now or self.now), detail=True
                )
                return _reply("ok", message, {"trigger": described})
            if "number" in params and "numbers" in params:
                raise ValueError("number与numbers不能同时提供")
            numbers = _numbers(params.get("numbers", params.get("number")))
            # Check all targets before starting a mixed pause/resume batch.
            if any(
                (self.store.get(self.owner, number) or {}).get("valuation_binding")
                for number in numbers
            ):
                raise ValueError("估值规则仅允许通过估值预览确认修改")
            if action == "remove":
                result = self.store.remove(
                    self.owner, numbers, expected_revision=params.get("expected_revision")
                )
                parts = []
                for field, label in (
                    ("removed", "已删除"),
                    ("already_deleted", "已不存在"),
                    ("not_found", "不存在"),
                ):
                    if result.get(field):
                        parts.append(
                            label + "触发器 " + "、".join(map(str, result[field]))
                        )
                submitted = int(result.get("submitted_actions", 0))
                uncertain = int(result.get("uncertain_actions", 0))
                if submitted:
                    parts.append(
                        f"另有{submitted}个动作已提交，将尽力停止；正在投递或已送达可能无法撤回"
                    )
                if uncertain:
                    parts.append(f"{uncertain}个动作投递结果不确定，不能声称已撤回")
                return _reply("removed", "；".join(parts) + "。", _clean(result))
            results = []
            for number in numbers:
                record = self.store.get(self.owner, number)
                if record is None or record.get("state") == "deleted":
                    results.append({"number": number, "status": "not_found"})
                    continue
                changed = self.store.set_state(
                    self.owner, number, "paused" if action == "pause" else "active"
                )
                results.append({"number": number, "status": changed["state"]})
            label = "暂停" if action == "pause" else "恢复"
            message = "；".join(
                f"触发器 {row['number']}"
                + ("不存在" if row["status"] == "not_found" else "已" + label)
                for row in results
            )
            return _reply(
                "updated",
                message + "。已提交动作将尽力停止，正在投递或已送达可能无法撤回。",
                {"results": results},
            )
        except (ValueError, TypeError, KeyError) as exc:
            message = (
                str(exc)
                .replace(self.owner, "[当前用户]")
                .replace(self.chat, "[当前会话]")
            )
            return _reply(
                "needs_clarification",
                "未确认变更：" + message[:500],
                {"reason": message[:500]},
            )

    def _visible(self, record: dict) -> bool:
        binding = record.get("valuation_binding")
        return binding is None or binding.get("chat") == self.chat
