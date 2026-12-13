"""Replay P1 prices through complete managed report builders, without transport."""

import html
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from bs4 import BeautifulSoup

from src.notification.email_notifier import EmailNotifier
from src.notification.feishu_notifier import FeishuNotifier
from src.notification.manager import NotifierManager
from src.notification.telegram_notifier import TelegramNotifier
from src.notification.valuation_context import valuation_html, valuation_summary
from tests.notification.test_quote_quality_rendering import (
    assessed_report as assessed_report,  # noqa: PLC0414
)


@pytest.fixture
def binding():
    # Frozen thresholds from the real reduced export, synthetic trigger and quote.
    path = Path(__file__).parents[1] / "valuation/fixtures/envelope.json"
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    stock = snapshot["stock"]
    hits = []
    for number, scenario in enumerate(("low", "base"), start=11):
        prices = stock["scenarios"][scenario]["hurdle_prices_quote"]
        hits.append(
            {
                "rule_ref": {"number": number, "revision": 1},
                "occurrence_id": f"event-{number}",
                "identity": {
                    key: snapshot[key] for key in ("symbol", "name", "currency")
                },
                "condition": {
                    "value": prices["0.07"],
                    "currency": snapshot["currency"],
                    "scenario": scenario,
                    "hurdle": "0.070",
                },
                "observed": {"last": "54.98", "observed_at": "2026-12-14T01:50:00Z"},
                "snapshot_ref": {"quote_as_of": snapshot["quote_as_of"]},
                "model_basis": stock["valuation_basis"],
            }
        )
    return {
        "number": 11,
        "chat_id": "offline",
        "reason": "触发测试",
        "valuation_hits": hits,
    }


@pytest.mark.parametrize("kind", ["brief", "daily"])
def test_managed_report_heads_and_partial_receipts(
    binding, assessed_report, monkeypatch, kind
):
    session, _ = assessed_report
    for flag in ("NOTIFICATIONS", "EMAIL", "FEISHU", "TELEGRAM"):
        monkeypatch.delenv("SKIP_" + flag, raising=False)
    config = {
        **session.config,
        "_trigger_context": {**binding, "kind": kind},
        "notification": {
            "email": {"enabled": True},
            "feishu": {"enabled": True},
            "telegram": {"enabled": True, "bot_token": "fake", "chat_id": "fake"},
        },
    }
    before = deepcopy(config)
    manager = NotifierManager(config)
    # Binding authentication is tested at worker level. Exercise real managed
    # adapters, stopping at the SMTP and HTTP boundaries.
    monkeypatch.setattr(manager.email, "_delivery_guard", lambda: None)
    monkeypatch.setattr(manager.email, "_get_server_info", dict)
    monkeypatch.setattr(manager.email, "_generate_daily_pdf", lambda *_: b"fixture")
    monkeypatch.setattr(manager.feishu, "_guard", lambda: None)
    monkeypatch.setattr(manager.feishu, "_token", "fixture")
    monkeypatch.setattr(manager.telegram, "_delivery_guard", lambda: None)
    mail, cards, messages = [], [], []

    def capture_mail(self, subject, body, **kwargs):
        mail.append(body)
        return {"status": "failed", "reason": "synthetic_smtp_failure"}

    def post(url, **kwargs):
        if "telegram" in url:
            messages.append(kwargs["data"]["text"])
            return SimpleNamespace(status_code=200, json=lambda: {"ok": True})
        cards.append(json.loads(kwargs["json"]["content"])["body"]["elements"])
        return SimpleNamespace(status_code=200, json=lambda: {"code": 0})

    monkeypatch.setattr(EmailNotifier, "_send_email", capture_mail)
    monkeypatch.setattr(requests, "post", post)
    receipt = (
        manager.send_brief_report(session, {})
        if kind == "brief"
        else manager.send_daily_report_from_session(session)
    )
    assert receipt["status"] == "partial"
    assert receipt["deliveries"]["email"]["status"] == "failed"
    for channel in ("feishu", "telegram"):
        assert receipt["deliveries"][channel]["status"] == "sent"
    assert len(mail) == 1
    soup = BeautifulSoup(mail[0], "html.parser")
    assert len(soup.body.select_one(".valuation-hits").find_all("p")) == 2
    assert any(element["tag"] == "table" for element in cards[0])
    outputs = (
        soup.body.get_text(" "),
        json.dumps(cards[0], ensure_ascii=False).replace("\\\\#", "#"),
        html.unescape(messages[0]),
    )
    for text in outputs:
        assert text.count("估值价格线命中") == 1
        for evidence in (
            "规则 #11",
            "规则 #12",
            "中国平安",
            "601318.SS",
            "悲观",
            "基准",
            "要求年回报率 7%",
            "命中价 54.98 CNY",
            "81.61820130527218 CNY",
            "154.5181729824904 CNY",
            "2026-12-14T09:50:00+08:00",
            "快照报价日 2026-12-11",
            "估值依据 model",
        ):
            assert evidence in text
        for code in session.config["stocks"]:
            assert text.index("规则 #12") < text.index(code)
    assert config == before


def test_no_hits_ignores_other_sources_and_does_not_inject_sections(binding):
    for config in (
        {},
        binding,
        {"_trigger_context": {"reason": json.dumps(binding)}},
        {"_trigger_context": {"valuation_hits": []}},
    ):
        assert valuation_summary(config) == valuation_html(config) == ""


def test_escaped_issuer_name_and_timezones(binding, assessed_report):
    session, _ = assessed_report
    hit = binding["valuation_hits"][0]
    hit["identity"].update(name="<at id=all>[x](url)</at>", market="US")
    hit["observed"]["observed_at"] = "2026-12-14T15:10:00+00:00"
    config = {"_trigger_context": binding}
    card = FeishuNotifier(config)._prepare_brief_report(session, {})["card"]
    content = card["body"]["elements"][0]["content"]
    assert r"\<at id=all\>\[x\]\(url\)" in content
    assert "美东时间 2026-12-14T10:10:00-05:00" in content
    assert "北京时间 2026-12-14T23:10:00+08:00" in content
    body = TelegramNotifier(config)._prepare_brief_report(session, {})[1]
    for output in (body, valuation_html(config)):
        assert "<at" not in output and "&lt;at id=all&gt;" in output


def test_long_telegram_report_preserves_summary_and_all_rows(
    binding, assessed_report, monkeypatch
):
    session, _ = assessed_report
    messages = []
    rows = [f"示例行 {i} · 价格 & 基本面" for i in range(200)]
    monkeypatch.setattr(
        "src.notification.telegram_notifier.fundamental_text", lambda _: "\n".join(rows)
    )
    monkeypatch.delenv("SKIP_NOTIFICATIONS", raising=False)
    monkeypatch.delenv("SKIP_TELEGRAM", raising=False)
    config = {
        "_trigger_context": binding,
        "notification": {
            "telegram": {"enabled": True, "bot_token": "fake", "chat_id": "fake"}
        },
    }

    def post(url, **kwargs):
        messages.append(kwargs["data"]["text"])
        return SimpleNamespace(status_code=200, json=lambda: {"ok": True})

    monkeypatch.setattr(requests, "post", post)
    assert TelegramNotifier(config).send_brief_report(session, {})["status"] == "sent"
    assert len(messages) > 1 and "估值价格线命中" in messages[0]
    actual = []
    for message in messages:
        assert message.count("<code>") == message.count("</code>")
        soup = BeautifulSoup(message, "html.parser")
        actual.extend(item.get_text() for item in soup.find_all("code"))
    assert actual == rows
