"""Official P/B/N title evidence, synthetic release envelope; no transport/TeX IO."""

import html
import json
import smtplib
from copy import deepcopy
from dataclasses import asdict
from types import SimpleNamespace

import pytest
import requests
from bs4 import BeautifulSoup

from src.notification import daily_pdf
from src.notification.announcement_context import (
    announcement_markdown,
    announcement_telegram_blocks,
    inject_announcement_html,
    render_announcement_context,
    safe_announcement_url,
)
from src.notification.email_notifier import EmailNotifier
from src.notification.feishu_notifier import FeishuNotifier
from src.notification.telegram_notifier import TelegramNotifier
from src.triggers.announcement_keywords import (
    compile_selection,
    load_catalog,
    match_announcement,
)
from tests.notification.test_quote_quality_rendering import (
    assessed_report as assessed_report,  # noqa: PLC0414 - shared pytest fixture
)
from tests.triggers.test_announcement_admission import VERSION, fixtures


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("no real network, mail or PDF compiler in rendering acceptance")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(smtplib, "SMTP", forbidden)
    monkeypatch.setattr(smtplib, "SMTP_SSL", forbidden)
    monkeypatch.setattr(daily_pdf, "_compile_pdf", forbidden)
    monkeypatch.setattr(EmailNotifier, "_get_server_info", lambda self: {})


@pytest.fixture
def payload():
    selection = compile_selection(
        topics=["asset_injection"],
        synonyms_version=VERSION,
        catalog=load_catalog(VERSION),
    )
    documents = []
    for purpose, raw in fixtures().items():
        match = match_announcement(selection, market="A", title=raw["title"])
        if purpose == "N":
            assert not match.matched
            continue
        assert match.matched
        documents.append(
            {
                "title": raw["title"],
                "url": raw["source_url"],
                "source": "cninfo",
                "document_id": raw["announcement_id"],
                "date": raw["publication_date"],
                "published_at": None,
                "time_precision": "date",
                "symbol": "000958",
                "first_seen": "2026-12-10T09:50:00+08:00",  # synthetic envelope
                "matched_keywords": list(match.matched_keywords),
                "matched_alias_ids": list(match.matched_alias_ids),
                "stage_hints": [asdict(h) for h in match.stage_hints],
                "match_evidence": [asdict(e) for e in match.evidence],
                "synonyms_version": VERSION,
                "coverage": "incomplete",
                "categories": [],
            }
        )
    return {
        "schema_version": "announcement-report-context-v1",
        "kind": "summary",
        "rule_label": '规则 <script>alert("x")</script> & 50%_#\n第二行',
        "rule_ref": "owner/rule:1",
        "release_id": "release-1",
        "batch_ids": ["batch-1", "batch-2"],
        "delay_reasons": ["daily_quota_occupied"],
        "documents": documents,
        "matched_symbols": ["000958"],
        "matched_keywords": ["资产注入"],
        "matched_alias_ids": ["asset_injection.share_purchase"],
    }


def configured(session, payload):
    return {**session.config, "_announcement_context": deepcopy(payload)}


def assert_evidence(text):
    for value in (
        "公告触发",
        "owner/rule:1",
        "release-1",
        "batch-1",
        "汇总",
        "000958",
        "资产注入",
        "发行股份购买资产",
        "解禁后续",
        "仅日期",
        "Asia/Shanghai",
        "incomplete",
        "周末 HK/SGX/US 不采",
    ):
        assert value in text
    assert fixtures()["N"]["title"] not in text
    assert "新资产注入发生" not in text and "C15" not in text


def test_pure_context_preserves_evidence_without_mutating_or_inventing(payload):
    before = deepcopy(payload)
    result = render_announcement_context({"_announcement_context": payload})
    assert_evidence(result.context_text)
    assert "asset_injection.share_purchase" in result.context_text
    assert "命中标题关键词；未分类" in result.context_text
    for doc in payload["documents"]:
        for hint in doc["stage_hints"]:
            assert hint["label"] in result.context_text
    assert "00:00:00" not in result.context_text
    assert payload == before
    soup = BeautifulSoup(result.context_html, "html.parser")
    assert soup.find("script") is None and soup.find("br")
    assert [a["href"] for a in soup.find_all("a")] == [
        d["url"] for d in payload["documents"]
    ]
    assert_evidence(soup.get_text())


def test_missing_stage_is_not_inferred_from_title(payload):
    for doc in payload["documents"]:
        doc["stage_hints"] = []
    text = render_announcement_context({"_announcement_context": payload}).context_text
    assert "阶段：未知（未提供阶段证据）" in text
    assert "阶段：解禁" not in text


def test_link_quotes_and_tex_commands_remain_literal(
    payload, assessed_report, monkeypatch
):
    session, frame = assessed_report
    url = 'https://example.test/item?q="onmouseover="bad&x=1'
    payload["documents"][0]["url"] = url
    payload["rule_label"] = r"\input{bad} # $ % & _ ^ ~"
    context = render_announcement_context({"_announcement_context": payload})
    anchor = BeautifulSoup(context.context_html, "html.parser").find("a")
    assert anchor["href"] == url and "onmouseover" not in anchor.attrs
    compiled = []
    monkeypatch.setattr(
        daily_pdf,
        "_compile_pdf",
        lambda path: (
            compiled.append(path.read_text(encoding="utf-8")) or b"%PDF-synthetic"
        ),
    )
    assert daily_pdf.generate_daily_pdf(
        session, frame, get_server_info=dict, context=context
    )
    assert r"\input{bad}" not in compiled[0]
    assert r"\textbackslash{}input\{bad\}" in compiled[0]


@pytest.mark.parametrize("value", [None, {}, [], "not-context"])
def test_empty_context_is_empty(value):
    config = {"_announcement_context": value, "_trigger_context": {"reason": "old"}}
    result = render_announcement_context(config)
    assert result.context_text == result.context_html == ""
    assert announcement_markdown(config) == ""
    assert announcement_telegram_blocks(config) == ()
    assert inject_announcement_html("<BODY>old</BODY>", config) == "<BODY>old</BODY>"


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/html,x",
        "file:///etc/passwd",
        "//example.test/x",
        "https://user:pass@example.test/x",
        "https://example.test/\nx",
        "https://example.test:bad/x",
        "https://example.test/\\x",
        "https://[bad/x",
    ],
)
def test_unsafe_links_never_become_anchors(payload, url):
    payload["documents"][0]["url"] = url
    assert safe_announcement_url(url) == ""
    context = render_announcement_context({"_announcement_context": payload})
    assert "链接无效或缺失" in context.context_text
    assert url not in context.context_text
    assert len(BeautifulSoup(context.context_html, "html.parser").find_all("a")) == 1


@pytest.mark.parametrize(
    "source,zone",
    [
        ("cninfo", "Asia/Shanghai"),
        ("sse", "Asia/Shanghai"),
        ("hkex", "Asia/Hong_Kong"),
        ("sgx", "Asia/Singapore"),
        ("sec", "America/New_York"),
        ("unknown", "来源时区未知"),
    ],
)
def test_source_date_precision_and_exact_timestamp(payload, source, zone):
    doc = payload["documents"][0]
    doc.update(source=source, published_at="2026-01-10T00:00:00+08:00")
    payload["documents"] = [doc]
    text = render_announcement_context({"_announcement_context": payload}).context_text
    assert f"仅日期；{zone}" in text
    assert "00:00:00" not in text
    doc.update(time_precision="timestamp", published_at="2026-01-10T18:22:00+08:00")
    text = render_announcement_context({"_announcement_context": payload}).context_text
    assert "2026-01-10T18:22:00+08:00" in text


def test_email_body_inside_body_and_pdf_wrapper_receives_context(
    assessed_report, payload, monkeypatch
):
    session, frame = assessed_report
    notifier = EmailNotifier(configured(session, payload))
    got = {}

    def pdf(*args, **kwargs):
        got.update(kwargs)
        return b"%PDF-synthetic"

    monkeypatch.setattr("src.notification.email_notifier.generate_daily_pdf", pdf)
    assert notifier._generate_daily_pdf(session, frame) == b"%PDF-synthetic"
    assert_evidence(got["context"].context_text)
    body = notifier._build_email_body(frame, report_as_of=session.created_at)
    soup = BeautifulSoup(body, "html.parser")
    assert soup.body.find("section", class_="announcement-context")
    assert soup.find("script") is None
    assert_evidence(soup.get_text())
    brief = notifier._prepare_brief_report(session, {})[1]
    assert_evidence(BeautifulSoup(brief, "html.parser").get_text())
    assert inject_announcement_html("fragment", notifier.config).endswith("fragment")


def test_pdf_tex_contains_context_escaped_links_and_no_carriage_return(
    assessed_report, payload, monkeypatch
):
    session, frame = assessed_report
    context = render_announcement_context(configured(session, payload))
    compiled = []
    monkeypatch.setattr(
        daily_pdf,
        "_compile_pdf",
        lambda path: (
            compiled.append(path.read_text(encoding="utf-8")) or b"%PDF-synthetic"
        ),
    )
    assert daily_pdf.generate_daily_pdf(
        session, frame, get_server_info=dict, context=context
    )
    tex = compiled[0]
    assert_evidence(tex)
    assert r"50\%\_\#" in tex and "\r" not in tex
    assert r"asset\_injection.share\_purchase" in tex
    assert r"\href{" + payload["documents"][0]["url"] in tex
    assert tex.index("公告触发") < tex.index("完整监控")


@pytest.mark.parametrize("brief", [False, True])
def test_feishu_payload_has_escaped_context_before_original_sections(
    assessed_report, payload, monkeypatch, brief
):
    session, _ = assessed_report
    payload["rule_label"] += " [click](javascript:evil) <at id=all>all</at>"
    notifier = FeishuNotifier(configured(session, payload))
    sent = []
    monkeypatch.setattr(
        notifier, "_post_card", lambda card: sent.append(card) or {"status": "sent"}
    )
    result = (
        notifier.send_brief_report(session, {})
        if brief
        else notifier.send_from_session(session)
    )
    assert result["status"] == "sent"
    content = sent[0]["card"]["body"]["elements"][0]["content"]
    # Markdown metacharacters are literal, never active tags/links.
    assert "\\<script\\>" in content and "\\[click\\]\\(javascript:evil\\)" in content
    assert "<at id=all>" not in content
    assert "asset\\_injection.share\\_purchase" in content
    assert_evidence(content)


@pytest.mark.parametrize("brief", [False, True])
@pytest.mark.parametrize("long_context", [False, True])
def test_telegram_actual_payload_escapes_and_retains_all_evidence(
    assessed_report, payload, monkeypatch, brief, long_context
):
    session, _ = assessed_report
    if long_context:
        payload["rule_label"] *= 300
    config = configured(session, payload)
    config["notification"] = {
        "telegram": {"enabled": True, "bot_token": "synthetic", "chat_id": "synthetic"}
    }
    notifier, sent = TelegramNotifier(config), []

    def post(url, *, data, **kwargs):
        sent.append(data)
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"ok": True, "result": {"message_id": len(sent)}},
        )

    monkeypatch.setattr(requests, "post", post)
    result = (
        notifier.send_brief_report(session, {})
        if brief
        else notifier.send_from_session(session)
    )
    assert result["status"] == "sent"
    text = "".join(row["text"] for row in sent)
    assert "&lt;script&gt;" in text and "<script>" not in text
    assert_evidence(html.unescape(text))
    assert (
        text.index("公告触发") < text.index("价格")
        if not brief
        else "公告触发" in sent[0]["text"]
    )
    assert all(row["parse_mode"] == "HTML" for row in sent)
    assert all(len(row["text"]) < 4000 for row in sent)
    for document in payload["documents"]:
        assert any(document["url"] in row["text"] for row in sent)


def test_long_telegram_context_is_lossless_and_entities_are_atomic(payload):
    payload["documents"][0]["title"] = "长标题<&>" * 2500
    config = {"_announcement_context": payload}
    blocks = announcement_telegram_blocks(config)
    assert len(blocks) > 2 and all(len(b) <= 3500 for b in blocks)
    assert (
        "".join(html.unescape(b) for b in blocks)
        == render_announcement_context(config).context_text
    )
    assert all(
        not b.endswith(("&", "&l", "&g", "&a", "&am", "&lt", "&gt", "&amp"))
        for b in blocks
    )
    for doc in payload["documents"]:
        assert any(html.escape(doc["url"], quote=False) in b for b in blocks)


def test_telegram_unknown_context_submission_halts_brief_body(
    assessed_report, payload, monkeypatch
):
    session, _ = assessed_report
    notifier = TelegramNotifier(configured(session, payload))
    calls = []
    monkeypatch.setattr(
        notifier,
        "_send",
        lambda *a, **kw: (
            calls.append(a) or {"status": "unknown", "reason": "synthetic_ack_lost"}
        ),
    )
    result = notifier.send_brief_report(session, {})
    assert result["status"] == "unknown"
    assert len(calls) == 1 and "公告触发" in calls[0][1]


def test_absent_context_preserves_four_outputs_and_ignores_legacy_context(
    assessed_report, monkeypatch
):
    session, frame = assessed_report
    baseline = deepcopy(session.config)
    legacy = {**baseline, "_trigger_context": {"reason": "old trigger"}}

    def capture(config):
        notifier = EmailNotifier(config)
        email = notifier._build_email_body(frame, report_as_of=session.created_at)
        tex, feishu, tg = [], [], []
        monkeypatch.setattr(
            daily_pdf,
            "_compile_pdf",
            lambda path: (
                tex.append(path.read_text(encoding="utf-8")) or b"%PDF-synthetic"
            ),
        )
        notifier._generate_daily_pdf(session, frame)
        f = FeishuNotifier(config)
        monkeypatch.setattr(
            f, "_post_card", lambda p: feishu.append(p) or {"status": "sent"}
        )
        f.send_from_session(session)
        t = TelegramNotifier(config)
        monkeypatch.setattr(
            t, "_send", lambda *a, **kw: tg.append((a, kw)) or {"status": "sent"}
        )
        t.send_from_session(session)
        return email, tex, feishu, tg

    old, absent = capture(baseline), capture(legacy)
    assert old == absent
    assert "公告触发" not in json.dumps(absent, ensure_ascii=False)
