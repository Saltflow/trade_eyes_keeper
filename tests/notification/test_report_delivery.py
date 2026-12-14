"""Offline report transport matrix. No SMTP server or provider endpoint is used."""

import hashlib
import smtplib
from email import policy
from email.parser import BytesParser
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pandas as pd
import pytest
import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader, PdfWriter

from src.notification.manager import NotifierManager
from src.notification.receipts import public_deliveries
from src.notification.report_policy import fundamental_rows
from src.notification.valuation_delivery import MAX_UPLOAD_BYTES, send_part


@pytest.fixture
def pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    stream = BytesIO()
    writer.write(stream)
    return stream.getvalue()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for channel in ("NOTIFICATIONS", "EMAIL", "FEISHU", "TELEGRAM"):
        monkeypatch.delenv("SKIP_" + channel, raising=False)
    blocked = Mock(side_effect=AssertionError("network disabled"))
    monkeypatch.setattr(requests.sessions.Session, "request", blocked)
    monkeypatch.setattr(smtplib, "SMTP", blocked)
    monkeypatch.setattr(smtplib, "SMTP_SSL", blocked)
    yield
    blocked.assert_not_called()


@pytest.fixture
def report(monkeypatch, tmp_path, pdf):
    config = {
        "email": {
            "smtp_server": "smtp.invalid",
            "sender_email": "sender@example.invalid",
            "sender_password": "fixture",
            "receiver_email": "receiver@example.invalid",
            "archive_dir": str(tmp_path),
        },
        "notification": {
            "email": {"enabled": True},
            "feishu": {"enabled": True, "webhook_url": "https://hook.invalid"},
            "telegram": {"enabled": True, "bot_token": "fixture", "chat_id": "fixture"},
        },
    }
    manager = NotifierManager(config)
    monkeypatch.setattr(manager.email, "_get_server_info", dict)
    monkeypatch.setattr(manager.email, "_generate_daily_pdf", Mock(return_value=pdf))
    smtp = MagicMock()
    server = smtp.return_value.__enter__.return_value
    server.send_message.return_value = {}
    monkeypatch.setattr(smtplib, "SMTP_SSL", smtp)
    posts = Mock(
        return_value=SimpleNamespace(
            status_code=200, json=lambda: {"code": 0, "ok": True}
        )
    )
    monkeypatch.setattr(requests, "post", posts)
    states = ("realtime", "delayed", "last_close", "unavailable")
    frame = pd.DataFrame(
        [
            {
                "stock_code": f"00000{i}",
                "stock_name": f"离线样例 <{i}>",
                "quote_status": state,
                "quote_as_of": "2026-12-01T09:30:00+08:00",
            }
            for i, state in enumerate(states, 1)
        ]
    )
    session = SimpleNamespace(get_all_dataframe=lambda: frame, announcements={})
    return manager, session, server, posts


def unpack(server):
    server.send_message.assert_called_once()
    message = server.send_message.call_args.args[0]
    parsed = BytesParser(policy=policy.default).parsebytes(message.as_bytes())
    html = parsed.get_body(("html",)).get_content()
    return BeautifulSoup(html, "html.parser"), list(parsed.iter_attachments())


@pytest.mark.parametrize("daily", [True, False])
def test_report_delivery_matrix(report, pdf, daily):
    manager, session, server, posts = report
    result = (
        manager.send_daily_report_from_session(session)
        if daily
        else manager.send_brief_report(session, {"label": "<b>简报</b>"})
    )
    assert result["status"] == "succeeded"
    assert set(result["deliveries"]) == {"email", "feishu", "telegram"}
    assert len(posts.call_args_list) == 2
    card, text = posts.call_args_list
    assert card.args[0] == "https://hook.invalid"
    assert card.kwargs["json"]["msg_type"] == "interactive"
    assert text.args[0].endswith("/sendMessage")
    assert text.kwargs["data"]["text"]
    assert all("files" not in call.kwargs for call in (card, text))

    doc, attachments = unpack(server)
    assert doc.select_one('meta[name="viewport"]')
    mail = result["deliveries"]["email"]
    if daily:
        assert doc.select_one(".attachment").get_text() == "附件 · 日报.pdf"
        assert len(doc.select(".summary-meter div")) == 4
        assert {bar["style"] for bar in doc.select(".summary-meter div")} == {
            "width:25.00%"
        }
        assert len(attachments) == 1
        part = attachments[0]
        assert part.get_content_type() == "application/pdf"
        assert part.get_filename() == "日报.pdf"
        assert part.get_payload(decode=True) == pdf
        assert len(PdfReader(BytesIO(part.get_payload(decode=True))).pages) == 1
        assert (
            mail["attachments"][0]["archive_sha256"] == hashlib.sha256(pdf).hexdigest()
        )
        assert mail["pdf"]["status"] == mail["smtp_status"] == "sent"
    else:
        manager.email._generate_daily_pdf.assert_not_called()
        assert attachments == [] and "pdf" not in mail
        assert doc.h2.find("b") is None and "<b>简报</b>" in doc.h2.get_text()
        rows = [
            [cell.get_text() for cell in row.select("td")]
            for row in doc.select("tbody tr")
        ]
        assert rows == fundamental_rows(session.get_all_dataframe())


@pytest.mark.parametrize(
    "payload,reason",
    [
        (None, "daily_pdf_unavailable"),
        (b"<html>error</html>", "daily_pdf_invalid"),
        (OSError("private path"), "daily_pdf_generation_failed"),
    ],
)
def test_html_and_pdf_failure_are_separately_visible(report, payload, reason):
    manager, session, server, _ = report
    renderer = manager.email._generate_daily_pdf
    if isinstance(payload, Exception):
        renderer.side_effect = payload
    else:
        renderer.return_value = payload
    result = manager.send_daily_report_from_session(session)
    doc, attachments = unpack(server)
    assert attachments == []
    assert doc.select_one(".attachment").get_text() == "本次未附 PDF"
    receipt = public_deliveries(result["deliveries"])["email"]
    assert result["status"] == receipt["status"] == "partial"
    assert receipt["smtp_status"] == "sent"
    assert receipt["pdf"] == {"status": "failed", "reason": reason}
    assert "private path" not in str(receipt)
    assert "example.invalid" not in str(receipt)


@pytest.mark.parametrize(
    "failure,status",
    [
        (smtplib.SMTPDataError(552, b"private error"), "failed"),
        (TimeoutError("private error"), "unknown"),
    ],
)
def test_attached_pdf_follows_smtp_outcome_without_retry(report, failure, status):
    manager, session, server, _ = report
    server.send_message.side_effect = failure
    result = manager.send_daily_report_from_session(session)
    server.send_message.assert_called_once()
    receipt = public_deliveries(result["deliveries"])["email"]
    assert receipt["smtp_status"] == receipt["pdf"]["status"] == status
    assert "private" not in str(receipt) and "archive" not in str(receipt)
    if status == "failed":
        assert receipt["smtp_code"] == 552
    assert result["status"] == "partial"


@pytest.mark.parametrize("outcome", ["accepted", "rejected", "revoked", "timeout"])
def test_private_feishu_pdf_requires_both_permissions_and_message_id(
    monkeypatch, pdf, outcome
):
    app, record = Mock(), Mock()
    app.get_tenant_token.return_value = "fixture"
    app.gate.is_allowed.side_effect = [True, outcome != "revoked"]
    rejected = outcome == "rejected"
    upload = SimpleNamespace(
        status_code=403 if rejected else 200,
        json=lambda: {"code": 10 if rejected else 0, "data": {"file_key": "file"}},
    )
    reply = SimpleNamespace(
        status_code=200, json=lambda: {"code": 0, "data": {"message_id": "receipt"}}
    )
    post = Mock(
        side_effect=[upload, requests.Timeout() if outcome == "timeout" else reply]
    )
    monkeypatch.setattr(requests, "post", post)
    receipt = send_part(app, "https://invalid", "chat", "report.pdf", pdf, record)
    call = post.call_args_list[0]
    assert call.args[0].endswith("/im/v1/files")
    assert call.kwargs["files"]["file"] == ("report.pdf", pdf, "application/pdf")
    if rejected:
        assert receipt["reason"] == "upload_failed"
        assert receipt["http_status"] == 403
        assert post.call_count == 1
        record.assert_not_called()
        return
    assert record.call_args.kwargs["status"] == "delivery_unknown"
    if outcome == "revoked":
        assert receipt["reason"] == "denied" and post.call_count == 1
        return
    assert post.call_count == 2 and post.call_args.kwargs["json"]["msg_type"] == "file"
    if outcome == "accepted":
        assert receipt["status"] == "delivered" and receipt["message_id"] == "receipt"
    else:
        assert receipt["status"] == "delivery_unknown"


def test_public_pdf_receipt_removes_private_and_malformed_metadata():
    mail = {
        "status": "unknown",
        "smtp_status": ["sent"],
        "pdf": {
            "status": {"value": "sent"},
            "reason": "rejected: recipient@example.invalid",
            "archive": "private.pdf",
        },
    }
    assert public_deliveries({"email": mail}) == {
        "email": {"status": "unknown", "pdf": {"status": "unknown"}}
    }


def test_private_feishu_rejects_oversize_before_token_lookup(pdf):
    app = Mock()
    content = pdf.ljust(MAX_UPLOAD_BYTES + 1, b" ")
    receipt = send_part(app, "https://invalid", "chat", "report.pdf", content, Mock())
    assert receipt == {"status": "failed", "reason": "file_too_large"}
    app.get_tenant_token.assert_not_called()
