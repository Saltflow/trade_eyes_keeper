"""Private Feishu IM delivery, independent from managed report fan-out."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import requests

from .feishu_notifier import _build_interactive_card

# Local per-part ceiling for private IM uploads, separate from provider quotas.
MAX_UPLOAD_BYTES = 20 * 1024 * 1024


def send_part(app, api: str, chat: str, name: str, body: str | bytes, record) -> dict:
    def enabled():
        return app._can_send() and app.gate.is_allowed(chat)

    if not enabled():
        return {"status": "failed", "reason": "denied"}
    if name != "summary" and len(body) > MAX_UPLOAD_BYTES:
        return {"status": "failed", "reason": "file_too_large"}
    token = app.get_tenant_token()
    if not token:
        return {"status": "failed", "reason": "credentials_unavailable"}
    headers = {"Authorization": "Bearer " + token}
    uploaded = {}
    stage = "upload" if name != "summary" else "send"
    start = time.monotonic()
    try:
        if name == "summary":
            kind = "interactive"
            content = _build_interactive_card(
                "单股估值研究",
                "",
                [{"tag": "div", "text": {"tag": "plain_text", "content": body}}],
            )
        else:
            image = name.endswith(".png")
            kind = "image" if image else "file"
            mime = "image/png" if image else "application/octet-stream"
            if name.endswith(".pdf"):
                mime = "application/pdf"
            upload = requests.post(
                f"{api}/im/v1/{kind}s",
                headers=headers,
                data={"image_type": "message"}
                if image
                else {"file_type": "stream", "file_name": name},
                files={kind: (name, body, mime)},
                timeout=(5, 60),
                allow_redirects=False,
            )
            result = upload.json()
            key = kind + "_key"
            value = (result.get("data") or {}).get(key)
            if (
                upload.status_code != 200
                or type(result.get("code")) is not int
                or result["code"] != 0
                or not isinstance(value, str)
                or not value.strip()
            ):
                return {
                    "status": "failed",
                    "reason": "upload_failed",
                    "http_status": upload.status_code,
                    "upload_code": result.get("code")
                    if type(result.get("code")) is int
                    else None,
                }
            uploaded = {
                "upload_status": "uploaded",
                "uploaded_at": datetime.now(timezone.utc).isoformat(),
                "upload_seconds": time.monotonic() - start,
            }
            record(status="delivery_unknown", reason="awaiting_send", **uploaded)
            content = {key: value}
        if not enabled():
            return dict(status="failed", reason="denied", **uploaded)
        stage = "send"
        response = requests.post(
            f"{api}/im/v1/messages?receive_id_type=chat_id",
            headers=headers,
            json={
                "receive_id": chat,
                "msg_type": kind,
                "content": json.dumps(content, ensure_ascii=False),
            },
            timeout=(5, 5),
            allow_redirects=False,
        )
        data = response.json()
        code = data.get("code")
        if type(code) is int and code != 0:
            return dict(status="failed", reason=f"feishu_{code}", **uploaded)
        message = (data.get("data") or {}).get("message_id")
        if (
            response.status_code == 200
            and type(code) is int
            and code == 0
            and isinstance(message, str)
            and message.strip()
        ):
            return dict(status="delivered", message_id=message, **uploaded)
        return dict(
            status="delivery_unknown", reason="missing_message_receipt", **uploaded
        )
    except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
        return dict(
            status="delivery_unknown" if stage == "send" else "failed",
            reason=stage + "_" + type(exc).__name__,
            **uploaded,
        )
