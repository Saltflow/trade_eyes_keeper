"""Offline four-output coverage tests; PDF source is never a compiled attachment."""

import hashlib
import socket
import tempfile
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from src.notification import daily_pdf
from src.notification.email_notifier import EmailNotifier
from src.notification.feishu_notifier import FeishuNotifier
from src.notification.report_builders import build_fund_announcement_notes
from src.notification.telegram_notifier import TelegramNotifier


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("coverage tests must not contact real providers or transports")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


def session_fixture(tmp_path, with_events=False):
    frame = pd.DataFrame([{"stock_code": "520550", "stock_name": "测试基金"}])
    config = {"email": {"archive_dir": str(tmp_path / "archive")}}
    notices = (
        {
            "520550": [
                {
                    "title": "基金收益分配公告",
                    "date": "2026-11-03",
                    "url": "https://example.test/dividend.pdf",
                }
            ]
        }
        if with_events
        else {}
    )
    return SimpleNamespace(
        config=config,
        announcements=notices,
        placements={},
        dividend_events=[],
        created_at="2026-11-04T12:00:00+08:00",
        get_all_dataframe=lambda: frame,
    )


def capture_outputs(monkeypatch, session):
    outputs, receipts = {}, {}

    def compile_source(path):
        outputs["pdf"] = path.read_text(encoding="utf-8")
        assert b"\r\n" not in path.read_bytes()
        # Implicit None: source captured, not a successful PDF compilation.

    def mail(self, subject, body, **kwargs):
        outputs["email"] = body
        assert kwargs["pdf_bytes"] is None
        return {"status": "sent"}  # Mock transport only.

    monkeypatch.setattr(daily_pdf, "_compile_pdf", compile_source)
    monkeypatch.setattr(EmailNotifier, "_get_server_info", lambda self: {})
    monkeypatch.setattr(EmailNotifier, "_send_email", mail)
    receipts["email"] = EmailNotifier(session.config).send_daily_report_from_session(
        session
    )
    for name, cls in (("feishu", FeishuNotifier), ("telegram", TelegramNotifier)):
        parts = []
        titles = []

        def send(self, title, body, _parts=parts, _titles=titles, **kwargs):
            _parts.append(body)
            _titles.append(title)
            return {"status": "sent"}

        monkeypatch.setattr(cls, "_send", send)
        receipts[name] = cls(session.config).send_daily_report_from_session(session)
        receipts[name]["captured_titles"] = titles
        outputs[name] = "\n".join(parts)
    return outputs, receipts


def successful(**extra):
    return {
        "scope": "mainland_fund",
        "source": "sse",
        "available": True,
        "complete": True,
        "status": "ok",
        "error": None,
        "selection_applied": True,
        "eligible_count": 8,
        "returned_count": 5,
        "truncated_count": 3,
        **extra,
    }


def failed(**extra):
    return {
        "scope": "mainland_fund",
        "source": "cninfo",
        "available": False,
        "complete": False,
        "status": "unavailable",
        "error": "FundAnnouncementError: incomplete pages",
        "selection_applied": False,
        "eligible_count": None,
        "returned_count": None,
        "truncated_count": None,
        **extra,
    }


TRUNCATED = "520550 · 上交所：另有 3 条通过白名单与采集窗口的公告，因条数上限未列入本次公告结果。"
GAP = "159655 · 巨潮：采集失败/覆盖不完整（错误类型：FundAnnouncementError）。"


@pytest.mark.parametrize("with_events", [False, True])
def test_all_four_outputs_show_identical_facts_even_without_event_rows(
    monkeypatch, tmp_path, with_events
):
    session = session_fixture(tmp_path, with_events)
    session.announcement_diagnostics = {"520550": successful(), "159655": failed()}
    snapshot = deepcopy(session.announcement_diagnostics)
    outputs, receipts = capture_outputs(monkeypatch, session)
    assert set(outputs) == {"email", "pdf", "feishu", "telegram"}
    for channel, text in outputs.items():
        if channel == "feishu":
            assert any(
                title.endswith(" · 事件速览")
                for title in receipts[channel]["captured_titles"]
            )
        else:
            assert "事件速览" in text, channel
        assert text.count(TRUNCATED) == 1, channel
        assert text.count(GAP) == 1, channel
        assert "暂无公告" not in text, channel
        assert "incomplete pages" not in text, channel
    assert session.announcement_diagnostics == snapshot
    assert receipts["email"]["smtp_status"] == "sent"
    assert receipts["email"]["pdf"] == {
        "status": "failed",
        "reason": "daily_pdf_unavailable",
        "label": "daily_pdf",
    }
    assert receipts["feishu"]["status"] == receipts["telegram"]["status"] == "sent"


def test_only_gap_still_opens_events_section_on_all_outputs(monkeypatch, tmp_path):
    session = session_fixture(tmp_path)
    session.announcement_diagnostics = {"159655": failed(truncated_count=99)}
    outputs, receipts = capture_outputs(monkeypatch, session)
    for channel, text in outputs.items():
        assert GAP in text
        if channel == "feishu":
            assert any(
                title.endswith(" · 事件速览")
                for title in receipts[channel]["captured_titles"]
            )
        else:
            assert "事件速览" in text
        assert "另有" not in text


@pytest.mark.parametrize(
    "change",
    [
        {"truncated_count": None},
        {"truncated_count": True},
        {"truncated_count": "3"},
        {"truncated_count": 3.0},
        {"truncated_count": -1},
        {"truncated_count": 0, "eligible_count": 5},
        {"eligible_count": 9},
        {"eligible_count": None},
        {"returned_count": -1},
        {"selection_applied": False},
        {"complete": None},
        {"available": None},
        {"status": "unavailable"},
        {"error": "SourceError: contradictory status"},
    ],
)
def test_untrusted_or_zero_counters_never_produce_a_number(change):
    assert build_fund_announcement_notes({"520550": successful(**change)}) == []


def test_partial_coverage_wins_over_stale_positive_truncation_counter():
    notes = build_fund_announcement_notes(
        {
            "520550": successful(
                complete=False, error="PaginationError: stopped", truncated_count=42
            )
        }
    )
    assert notes == [
        "520550 · 上交所：采集失败/覆盖不完整（错误类型：PaginationError）。"
    ]


@pytest.mark.parametrize("diagnostics", [None, {}, [], "unavailable"])
def test_absent_or_old_diagnostics_do_not_invent_a_gap(diagnostics):
    assert build_fund_announcement_notes(diagnostics) == []


def test_only_mainland_fund_diagnostics_are_projected():
    diagnostics = {code: failed() for code in ("601088", "00700", "VOO", "C38U.SI")}
    diagnostics.update(
        {
            "508091": failed(source="sse"),
            "180101": failed(),
            "520550": failed(scope="equity"),
            "159655": None,
        }
    )
    assert build_fund_announcement_notes(diagnostics) == [
        "180101 · 巨潮：采集失败/覆盖不完整（错误类型：FundAnnouncementError）。",
        "508091 · 上交所：采集失败/覆盖不完整（错误类型：FundAnnouncementError）。",
    ]


def test_count_comes_from_diagnostics_not_visible_rows(monkeypatch, tmp_path):
    session = session_fixture(tmp_path, with_events=True)
    session.announcements["520550"][0]["date"] = (
        "2024-01-01"  # Display expiry removes it.
    )
    session.announcement_diagnostics = {
        "520550": successful(truncated_count=7, eligible_count=12)
    }
    outputs, _ = capture_outputs(monkeypatch, session)
    for text in outputs.values():
        assert "另有 7 条" in text
        assert "2024-01-01" not in text


def test_new_notes_are_escaped_for_html_and_pdf_without_crlf(monkeypatch, tmp_path):
    session = session_fixture(tmp_path)
    session.announcement_diagnostics = {
        "159655": failed(error="Source_Error_%&$<bad>\r\n: private provider body")
    }
    outputs, _ = capture_outputs(monkeypatch, session)
    for channel in ("email", "feishu", "telegram"):
        assert "Source_Error_%&amp;$&lt;bad&gt;" in outputs[channel]
        assert "<bad>" not in outputs[channel]
    assert r"Source\_Error\_\%\&\$<bad>" in outputs["pdf"]
    assert "Source_Error_%&$" not in outputs["pdf"]
    assert "\r\n" not in outputs["pdf"]
    assert "private provider body" not in "".join(outputs.values())


# SHA256 of full outputs captured before round 3, with the exact fixture above.
# PDF entries hash rendered source only, never purported compiled PDF bytes.
LEGACY_HASHES = {
    False: {
        "pdf": "fd4b702ae7ae6e27da3f6a100d6900d32d782dcef942bf3f435b770bf8e841b8",
        "email": "888b25b4f1f8284e47a0a4dc1f48c42605518a5ce25ea3e3ca0880fd7ff85d73",
        "feishu": "ccce6ecb8da346cb3cd9ef60e761cad4dfb960c3da117bd4bd35d69e304d26cd",
        "telegram": "cd91d5ba2fac00f1995489888fd96627f292e849a02633449e4372fc7bea40c3",
    },
    True: {
        "pdf": "5c397d28b4cbe657b8c159578aeea0341c9b637d3710743a28c3e692509b8cd4",
        "email": "62002f7f51525fbc5b49fc96bec5582ea3eca83753b22434d007ff6d29a46d7d",
        "feishu": "a9dadaa07bbef97227c8e2955146e7dc6c77e05490d52ef09f3b01365e9d8e95",
        "telegram": "ee48fe370b70565bd84da4321e05b3bbfbf2cb96245e26c23c20cf79e670a6ad",
    },
}


@pytest.mark.parametrize("with_events", [False, True])
@pytest.mark.parametrize("diagnostics_present", [False, True])
def test_legacy_session_outputs_match_pre_round3_bytes(
    monkeypatch, tmp_path, with_events, diagnostics_present
):
    session = session_fixture(tmp_path, with_events)
    if diagnostics_present:
        session.announcement_diagnostics = None
    outputs, _ = capture_outputs(monkeypatch, session)
    assert {
        key: hashlib.sha256(value.encode()).hexdigest()
        for key, value in outputs.items()
    } == LEGACY_HASHES[with_events]


def test_compiler_absence_stays_missing_attachment_not_fake_pdf(monkeypatch, tmp_path):
    session = session_fixture(tmp_path)
    session.announcement_diagnostics = {"159655": failed()}
    captured = []

    def absent_compiler(*args, **kwargs):
        raise FileNotFoundError("xelatex unavailable")

    monkeypatch.setattr("subprocess.run", absent_compiler)
    monkeypatch.setattr(EmailNotifier, "_get_server_info", lambda self: {})

    def send(self, subject, body, **kwargs):
        captured.append((body, kwargs))
        return {"status": "sent"}

    monkeypatch.setattr(EmailNotifier, "_send_email", send)
    receipt = EmailNotifier(session.config).send_daily_report_from_session(session)
    assert GAP in captured[0][0]
    assert captured[0][1]["pdf_bytes"] is None
    assert receipt["smtp_status"] == "sent" and receipt["pdf"]["status"] == "failed"


@pytest.mark.parametrize("enabled", [False, True])
def test_real_main_entrypoint_snapshots_diagnostics_on_actual_session(
    monkeypatch, enabled
):
    import main
    from src.models.schemas import SessionContext
    from src.session.session_manager import SessionManager

    config = {"stocks": ["520550"], "announcements": {"enable": enabled}}
    manager = SessionManager(config)
    source_diagnostics = {"520550": successful()}
    collector = SimpleNamespace(
        announcement_diagnostics=source_diagnostics,
        get_recent_important_announcements=Mock(return_value={"520550": []}),
    )
    monkeypatch.setattr(main, "SessionManager", lambda config: manager)
    monkeypatch.setattr(main, "AnnouncementFetcher", lambda config: collector)
    monkeypatch.setattr(
        "src.data.web_crawler.StockWebCrawler",
        lambda config: SimpleNamespace(fetch_placement_data=lambda code: None),
    )

    def stop_before_prices(stage):
        if stage == "daily_stock_data":
            raise RuntimeError("test stops before prices, rendering and delivery")

    result = main.run_daily_task(force=True, config=config, progress=stop_before_prices)
    assert result.status == "failed"  # Deliberate stop, not a real report acceptance.
    session = next(iter(manager._sessions.values()))
    assert isinstance(session, SessionContext)
    if enabled:
        collector.get_recent_important_announcements.assert_called_once_with(
            ["520550"], 7, 420
        )
        assert session.announcement_diagnostics == source_diagnostics
        source_diagnostics["520550"]["truncated_count"] = 99
        assert session.announcement_diagnostics["520550"]["truncated_count"] == 3
    else:
        collector.get_recent_important_announcements.assert_not_called()
        assert getattr(session, "announcement_diagnostics", None) is None
