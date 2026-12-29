"""Frozen option hits travel in existing managed reports, never a second send."""

import html
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
import requests
from bs4 import BeautifulSoup

from src.notification import daily_pdf
from src.notification.email_notifier import EmailNotifier
from src.notification.manager import NotifierManager
from src.notification.valuation_context import valuation_summary
from tests.notification.test_quote_quality_rendering import (
    assessed_report as assessed_report,  # noqa: PLC0414
)
from tests.notification.test_valuation_context import (
    binding as binding,  # noqa: PLC0414
)


def _option_hit(symbol, number, summary):
    return {
        "identity": {"symbol": symbol},
        "rule_ref": {"number": number, "revision": 1},
        "observed": {
            "observed_at": "2026-12-25T01:50:00Z",
            "option_summary": summary,
        },
    }


@pytest.mark.parametrize("kind", ["daily", "brief"])
@pytest.mark.parametrize("mixed", [False, True])
def test_frozen_options_all_channels(
    assessed_report, binding, monkeypatch, kind, mixed, tmp_path
):
    session, _ = assessed_report
    session.daily_options = (
        "ETF 期权估值",
        "510300 · 认购熊差\n平均净利 -12 · P10 -70 / P90 +30 · 年化 -5%",
        "588000 · 认购牛差\n开仓保证金约 1800 · 组合维持 0",
    )
    hits = [
        _option_hit("510300", 20, "认购熊市价差 · 年化 5% · <at id=all>"),
        _option_hit("588000", 21, "领口 · 到期跌 10% · 损失 9458 元 & 已计摩擦"),
    ]
    if mixed:
        hits.extend(binding["valuation_hits"])
    config = {
        **session.config,
        "_trigger_context": {**binding, "kind": kind, "valuation_hits": hits},
        "notification": {
            "email": {"enabled": True},
            "feishu": {"enabled": True},
            "telegram": {"enabled": True, "bot_token": "fake", "chat_id": "fake"},
        },
    }
    before = deepcopy(config)
    for name in ("NOTIFICATIONS", "EMAIL", "FEISHU", "TELEGRAM"):
        monkeypatch.delenv("SKIP_" + name, raising=False)

    # Stop at the transport and compiler boundaries, render everything else.
    mail, cards, messages, latex = [], [], [], []

    def post(url, **kwargs):
        if "telegram" in url:
            messages.append(kwargs["data"]["text"])
            return SimpleNamespace(status_code=200, json=lambda: {"ok": True})
        cards.append(json.loads(kwargs["json"]["content"])["body"]["elements"])
        return SimpleNamespace(status_code=200, json=lambda: {"code": 0})

    def smtp(self, subject, body, **kwargs):
        mail.append(body)
        return {"status": "sent", "reason": "isolated_transport"}

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(EmailNotifier, "_send_email", smtp)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr(
        daily_pdf,
        "_compile_pdf",
        lambda path: latex.append(path.read_text("utf8")) or b"%PDF-test",
    )
    manager = NotifierManager(config)
    monkeypatch.setattr(manager.email, "_delivery_guard", lambda: None)
    monkeypatch.setattr(manager.email, "_get_server_info", dict)
    monkeypatch.setattr(manager.feishu, "_guard", lambda: None)
    monkeypatch.setattr(manager.feishu, "_token", "fixture")
    monkeypatch.setattr(manager.telegram, "_delivery_guard", lambda: None)
    receipt = (
        manager.send_brief_report(session, {})
        if kind == "brief"
        else manager.send_daily_report_from_session(session)
    )
    assert receipt["status"] == "succeeded"
    assert len(mail) == 1 and len(latex) == int(kind == "daily")
    assert "<at" not in mail[0] and "<at" not in messages[0]
    card = json.dumps(cards, ensure_ascii=False)
    assert r"\\<at id=all\\>" in card
    outputs = [
        BeautifulSoup(mail[0], "html.parser").body.get_text(" "),
        card.replace("\\\\#", "#"),
        html.unescape("\n".join(messages)),
    ]
    for text in outputs:
        assert text.count("ETF 期权估值") == int(kind == "daily")
        assert ("P90 +30" in text and "组合维持 0" in text) == (kind == "daily")
        assert text.count("期权条件命中") == 1
        assert text.count("规则 #20 · 510300") == text.count("规则 #21 · 588000") == 1
        assert "2026-12-25T09:50:00+08:00" in text
        assert "认购熊市价差" in text and "损失 9458 元" in text
        assert ("命中价 54.98 CNY" in text) == mixed
        for code in session.config["stocks"]:
            assert code in text
    if latex:
        assert "P90 +30" in latex[0] and "组合维持 0" in latex[0]
        assert latex[0].count("期权条件命中") == 1
        assert r"规则 \#20 · 510300" in latex[0] and r"年化 5\%" in latex[0]
        assert r"规则 \#21 · 588000" in latex[0] and r"元 \& 已计摩擦" in latex[0]
    assert config == before


def test_option_summary_only_from_frozen_hits():
    unbound = {"option_summary": "不可信消息"}
    assert valuation_summary(unbound) == ""
    assert valuation_summary({"_trigger_context": unbound}) == ""
