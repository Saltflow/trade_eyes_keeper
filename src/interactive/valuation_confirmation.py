"""Match the original user command before it crosses durable queue boundaries."""

from __future__ import annotations

import hashlib
import json
import re

TOKEN = re.compile(r"v[trs]_[0-9a-f]{32}")
COMMAND = re.compile(r"确认估值规则 (vt_[0-9a-f]{32})")
REPORT_COMMAND = re.compile(r"确认发送估值报告 (vr_[0-9a-f]{32})")
HIDDEN = "[估值令牌已隐藏]"
REDACTED_COMMAND = "确认估值规则 " + HIDDEN
REDACTED_REPORT = "确认发送估值报告 " + HIDDEN


def digest(text: str) -> str | None:
    match = COMMAND.fullmatch(text) or REPORT_COMMAND.fullmatch(text)
    if not match:
        match = re.fullmatch(r"/tek 确认订阅 [A-Z0-9.-]+ (vs_[0-9a-f]{32})", text)
    return hashlib.sha256(match[1].encode()).hexdigest() if match else None


def standalone(message: dict) -> bool:
    return (
        message.get("message_type", "text") == "text"
        and not message.get("parent_id")
        and not message.get("root_id")
    )


def protect_ingress(payload: dict) -> dict:
    """Remove plaintext even in a quoted/negated command. Ignore supplied digests."""
    payload = dict(payload)
    payload.pop("_valuation_digest", None)
    event = payload["event"]
    message = event["message"]
    content = message.get("content")
    if not isinstance(content, str):
        return payload
    try:
        body = json.loads(content)
    except ValueError:
        body = None
    # Preserve literal escapes in ordinary messages, but catch escaped token text.
    encoded = json.dumps(body, ensure_ascii=False) if body else content
    if not TOKEN.search(encoded):
        return payload
    if isinstance(body, dict) and standalone(message):
        text = body.get("text")
        if isinstance(text, str):
            # The host later checks the authenticated bot mention and exact
            # normalized text as well. An arbitrary prefix cannot authorize.
            text = re.sub(r"^@_user_\d+\s*", "", text.strip())
            if value := digest(text):
                payload["_valuation_digest"] = value
    payload["event"] = {
        **event,
        "message": {**message, "content": TOKEN.sub(HIDDEN, encoded)},
    }
    return payload
