"""Trigger email follows configured delivery, with durable binding checks."""

from __future__ import annotations

import html
import re
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from ..core.config_store import ConfigStore
from ..core.report_execution import runtime_path
from ..interactive.security import BotAccess
from ..notification.email_notifier import EmailNotifier
from ..notification.settings import channel_enabled
from .delivery import binding_status

_PROFILE_DEFAULTS = {
    "smtp_server": "",
    "smtp_port": 465,
    "sender_email": "",
    "sender_password": "",
    "receiver_email": "",
    "enable_tls": False,
    "enable_ssl": True,
}


def _profile(config):
    settings = config.get("email") or {}
    if not isinstance(settings, dict):
        raise TypeError("email profile must be an object")
    return tuple(
        settings.get(key, default) for key, default in _PROFILE_DEFAULTS.items()
    )


def _event_url(value):
    if not isinstance(value, str) or re.search(r"[\x00-\x20\x7f]", value):
        return ""
    try:
        parts = urlsplit(value)
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
            return ""
        if parts.username is not None or parts.password is not None:
            return ""
    except ValueError:
        return ""
    return html.escape(value, quote=True)


def _trigger_context_html(binding):
    def escape(value):
        return html.escape(str(value or ""), quote=True)

    # Match the daily card palette/width; email clients may discard <style>.
    paragraph_style = "margin:8px 0 0;font-size:12px;line-height:1.6;color:#fff;"
    lines = [
        (
            '<div style="padding:12px 16px 0;">'
            '<section class="trigger-context" style="max-width:680px;margin:0 auto;'
            'box-sizing:border-box;padding:14px 16px;border-radius:8px;'
            'background:#173b62;color:#fff;font-size:12px;line-height:1.6;'
            "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',"
            "'Microsoft YaHei','PingFang SC',sans-serif;"
            'overflow-wrap:anywhere;word-break:break-word;">'
            '<h2 style="margin:0;color:#fff;font-size:15px;font-weight:700;'
            'line-height:1.6;">触发报告</h2>'
        ),
        f'<p style="{paragraph_style}">{escape(binding.get("reason"))}</p>',
    ]
    events = binding.get("events")
    if isinstance(events, list):
        for event in events:
            if not isinstance(event, dict):
                continue
            title = escape(event.get("title") or "公告")
            url = _event_url(event.get("url"))
            if url:
                title = (
                    f'<a href="{url}" rel="noopener noreferrer" '
                    'style="color:#dbe8f4;text-decoration:underline;">'
                    f"{title}</a>"
                )
            details = " · ".join(
                escape(event.get(key))
                for key in ("symbol", "report_period", "published_at", "source")
                if event.get(key)
            )
            if event.get("day_offset") is not None:
                details += " · " + escape(
                    "公告当天"
                    if event["day_offset"] == 0
                    else f"公告后第{event['day_offset']}天"
                )
            lines.append(
                f'<p style="{paragraph_style}">'
                f"<strong>{title}</strong><br>{details}</p>"
            )
    lines.append("</section></div>")
    return "".join(lines)


class TriggerEmailNotifier(EmailNotifier):
    """Pin SMTP destinations and check revocation again immediately before DATA."""

    def __init__(self, config):
        super().__init__(deepcopy(config))
        self.binding = self.config.get("_trigger_context") or {}
        self._email_profile = _profile(self.config)

    def _delivery_guard(self):
        if not channel_enabled(self.config, "email"):
            return {"status": "skipped", "reason": "email_channel_disabled"}
        state = binding_status(self.config)
        if state != "allowed":
            return {
                "status": "skipped" if state == "revoked" else "failed",
                "reason": "trigger_revoked"
                if state == "revoked"
                else "trigger_binding_invalid",
            }
        try:
            current = ConfigStore(Path(self.binding["config_path"])).load_runtime()
            if runtime_path(current).resolve() != runtime_path(self.config).resolve():
                return {"status": "failed", "reason": "trigger_profile_changed"}
            if not channel_enabled(current, "email"):
                return {"status": "skipped", "reason": "email_channel_disabled"}
            access = BotAccess(current, "feishu", allow_wildcard=True)
            if not access.enabled or not access.gate.is_allowed(
                self.binding.get("chat_id")
            ):
                return {"status": "skipped", "reason": "trigger_chat_unauthorized"}
            if _profile(current) != self._email_profile:
                return {"status": "failed", "reason": "trigger_email_profile_changed"}
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            yaml.YAMLError,
        ):
            return {"status": "failed", "reason": "trigger_configuration_unavailable"}
        return None

    def send_from_session(self, session):
        guard = self._delivery_guard()
        return guard if guard else super().send_from_session(session)

    def send_daily_report_from_session(self, session):
        guard = self._delivery_guard()
        return guard if guard else super().send_daily_report_from_session(session)

    def send_brief_report(self, session, report_config):
        guard = self._delivery_guard()
        return guard if guard else super().send_brief_report(session, report_config)

    def _send_email(self, subject, body, *args, **kwargs):
        guard = self._delivery_guard()
        if guard:
            return guard
        prefix = {"daily": "触发日报", "brief": "触发简报"}[self.binding["kind"]]
        subject = f"{prefix} #{self.binding.get('number', '?')} · {subject}"
        context = _trigger_context_html(self.binding)
        match = re.search(r"<body\b[^>]*>", body, re.IGNORECASE)
        body = (
            body[: match.end()] + context + body[match.end() :]
            if match
            else context + body
        )
        return super()._send_email(subject, body, *args, **kwargs)
