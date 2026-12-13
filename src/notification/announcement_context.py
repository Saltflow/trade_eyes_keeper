"""Pure presentation of frozen S4a evidence; never classify or fetch documents."""

from __future__ import annotations

import html
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

# Same source-local date contract as S2; no publication clock is synthesized.
SOURCE_ZONES = {
    "cninfo": "Asia/Shanghai",
    "sse": "Asia/Shanghai",
    "hkex": "Asia/Hong_Kong",
    "sgx": "Asia/Singapore",
    "sec": "America/New_York",
}
REASONS = {
    "late_or_delayed_admission": "跨日发现或延后接纳",
    "daily_quota_occupied": "发现日首发额度已占用",
    "same_day_first_batch": "同日首次批次",
    "business_fingerprint_revision": "公告业务内容修订",
    "stage_changed": "公告阶段变化",
    "revision_or_stage_bypasses_cooldown": "修订或阶段变化不受原冷却限制",
    "no_proven_series": "无已证明的重复系列",
}
# Design §5.1 / §8.3, approved discrete slots and disclosed coverage gaps.
COVERAGE_NOTE = (
    "采集时段（Asia/Shanghai）：工作日 09:50/11:00/13:30/14:30/19:00；"
    "周末 10:00/14:00/19:00 仅规则点名的 A股公司/基金/REIT。"
    "周末 09:50 仅汇总；周末 HK/SGX/US 不采。"
    "19:00 后至次日首槽及 23:00–07:00 不采集，不能保证当天发现全部公告。"
    "日期级公告按来源当地日期次日结束前发现准入。"
)
# Existing Telegram sender splits at 4000 characters. Reserve 500 for its
# title/section/part prefix; escape BEFORE chunking so entities are never split.
TELEGRAM_CONTEXT_BODY_LIMIT = 3500


@dataclass(frozen=True)
class ContextLine:
    text: str
    url: str = ""


@dataclass(frozen=True)
class AnnouncementContext:
    context_text: str = ""
    context_html: str = ""
    lines: tuple[ContextLine, ...] = ()


def _text(value) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)


def _values(value) -> list:
    return list(value) if isinstance(value, (list, tuple)) else []


def _join(value) -> str:
    return "、".join(_text(v) for v in _values(value) if v is not None)


def safe_announcement_url(value) -> str:
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value):
        return ""
    if "\\" in value or "\x7f" in value:
        return ""
    try:
        parts = urlsplit(value)
        if (
            parts.scheme.lower() not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
        ):
            return ""
        _ = parts.port  # Reject malformed ports too.
    except ValueError:
        return ""
    return value


def render_announcement_context(config: Mapping | None) -> AnnouncementContext:
    """Return empty output without context; only display frozen, provided facts."""
    context = (
        config.get("_announcement_context") if isinstance(config, Mapping) else None
    )
    if not isinstance(context, Mapping) or not context:
        return AnnouncementContext()
    lines = []

    def add(label, value):
        lines.append(ContextLine(f"{label}：{_text(value) or '未提供'}"))

    add("规则", context.get("rule_label"))
    add("规则引用", context.get("rule_ref"))
    add("Release", context.get("release_id"))
    add("Batch", _join(context.get("batch_ids")) or context.get("batch_id"))
    kind = context.get("kind")
    add(
        "发送方式",
        {"immediate": "即时（immediate）", "summary": "汇总（summary）"}.get(
            kind, kind
        ),
    )
    add(
        "延迟/准入原因",
        "；".join(
            f"{REASONS.get(str(r), str(r))} [{r}]"
            for r in _values(context.get("delay_reasons"))
        ),
    )
    add("命中标的", _join(context.get("matched_symbols")))
    add("命中关键词", _join(context.get("matched_keywords")))
    add("命中别名", _join(context.get("matched_alias_ids")))
    for index, doc in enumerate(_values(context.get("documents")), 1):
        if not isinstance(doc, Mapping):
            continue
        add(f"公告 {index}", doc.get("title"))
        add("标的/来源", f"{_text(doc.get('symbol'))} / {_text(doc.get('source'))}")
        source_zone = SOURCE_ZONES.get(str(doc.get("source")), "来源时区未知")
        if doc.get("time_precision") == "date":
            add(
                "发布时间",
                f"{_text(doc.get('date')) or '日期未提供'}（仅日期；{source_zone}）",
            )
        elif doc.get("published_at"):
            add("发布时间", doc["published_at"])
        else:
            add("发布时间", "未知（无精确时间证据）")
        add("首次发现", doc.get("first_seen"))
        url = safe_announcement_url(doc.get("url"))
        lines.append(
            ContextLine(f"原文：{url}" if url else "原文：链接无效或缺失", url)
        )
        add("关键词", _join(doc.get("matched_keywords")))
        add("别名 ID", _join(doc.get("matched_alias_ids")))
        add("别名版本", doc.get("synonyms_version"))
        for evidence in _values(doc.get("match_evidence")):
            if isinstance(evidence, Mapping):
                add("命中片段", evidence.get("raw_fragment"))
                add("匹配表达", evidence.get("phrase"))
        hints = [h for h in _values(doc.get("stage_hints")) if isinstance(h, Mapping)]
        add(
            "阶段",
            "；".join(_text(h.get("label") or h.get("code")) for h in hints)
            or "未知（未提供阶段证据）",
        )
        for hint in hints:
            if hint.get("raw_fragment"):
                add("阶段证据", hint["raw_fragment"])
        categories = _join(doc.get("categories"))
        add("分类", categories or "命中标题关键词；未分类")
        add("本次采集覆盖", doc.get("coverage"))
    add("覆盖说明", COVERAGE_NOTE)
    add("额外覆盖缺口", _join(context.get("coverage_gaps")) or "未提供额外覆盖诊断")
    add("最近成功覆盖", context.get("last_successful_coverage") or "未提供时间证据")
    add(
        "A+H 排除及 A 端缺口",
        context.get("ah_coverage") or "未提供规则排除/对端监控证据",
    )
    text = "公告触发\n" + "\n".join(line.text for line in lines)
    paragraphs = []
    for line in lines:
        body = html.escape(line.text, quote=True).replace("\n", "<br>")
        if line.url:
            body = (
                f'<a href="{html.escape(line.url, quote=True)}" '
                'rel="noopener noreferrer" style="color:#dbe8f4;">' + body + "</a>"
            )
        paragraphs.append(f'<p style="margin:8px 0 0;line-height:1.6;">{body}</p>')
    markup = (
        '<div style="padding:12px 16px 0;"><section class="announcement-context" '
        'style="max-width:680px;margin:0 auto;box-sizing:border-box;padding:14px 16px;'
        "border-radius:8px;background:#173b62;color:#fff;font-size:12px;"
        'line-height:1.6;overflow-wrap:anywhere;word-break:break-word;">'
        '<h2 style="margin:0;color:#fff;font-size:15px;">公告触发</h2>'
        + "".join(paragraphs)
        + "</section></div>"
    )
    return AnnouncementContext(text, markup, tuple(lines))


def inject_announcement_html(body: str, config: Mapping) -> str:
    return prepend_report_html(body, render_announcement_context(config).context_html)


def prepend_report_html(body: str, context: str) -> str:
    """Place a previously escaped section inside the report body."""
    if not context:
        return body
    match = re.search(r"<body\b[^>]*>", body, re.IGNORECASE)
    return (
        (body[: match.end()] + context + body[match.end() :])
        if match
        else context + body
    )


def announcement_markdown(config: Mapping) -> str:
    """Literal evidence in Feishu markdown: no injected links/tags/mentions."""
    text = render_announcement_context(config).context_text
    return re.sub(r"([\\`*_{}\[\]()<>#!~|])", r"\\\1", text)


def announcement_telegram_blocks(config: Mapping) -> tuple[str, ...]:
    """HTML-safe plain text; bounded blocks fit the existing Telegram sender."""
    text = render_announcement_context(config).context_text
    if not text:
        return ()
    blocks, block, length = [], [], 0
    for line in text.splitlines(keepends=True):
        escaped_line = html.escape(line, quote=False)
        # Keep normal source URLs and evidence paragraphs in a single message.
        # Oversized individual lines still split losslessly at entity boundaries.
        parts = (
            [escaped_line]
            if len(escaped_line) <= TELEGRAM_CONTEXT_BODY_LIMIT
            else (html.escape(char, quote=False) for char in line)
        )
        for escaped in parts:
            if length + len(escaped) > TELEGRAM_CONTEXT_BODY_LIMIT:
                blocks.append("".join(block))
                block, length = [], 0
            block.append(escaped)
            length += len(escaped)
    if block:
        blocks.append("".join(block))
    return tuple(blocks)
