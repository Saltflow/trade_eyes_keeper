"""Offline four-output coverage tests; PDF source is never a compiled attachment."""

import hashlib
import socket
import tempfile
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from src.data.announcement_fetcher import AnnouncementFetcher
from src.notification import daily_pdf
from src.notification.email_notifier import EmailNotifier
from src.notification.feishu_notifier import FeishuNotifier
from src.notification.report_builders import (
    build_daily_event_rows,
    build_fund_announcement_notes,
    report_data_readiness,
)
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


def capture_outputs(monkeypatch, session, notifier_config=None):
    outputs, receipts = {}, {}
    notifier_config = session.config if notifier_config is None else notifier_config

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
    receipts["email"] = EmailNotifier(notifier_config).send_daily_report_from_session(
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
        receipts[name] = cls(notifier_config).send_daily_report_from_session(session)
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
        "selection_count_version": "display_window_v1",
        "display_as_of": "2026-11-04",
        "display_lookback_months": 2,
        "display_cutoff": "2026-09-04",
        "selection_input_count": 8,
        "pre_display_candidate_count": 8,
        "display_candidate_count": 8,
        "undated_candidate_count": 0,
        "display_excluded_count": 0,
        "display_invalid_date_count": 0,
        "display_future_count": 0,
        "selection_duplicate_count": 0,
        "selection_policy_rejected_count": 0,
        "selection_branch": "important",
        "selection_limit": 5,
        "selection_candidate_count": 8,
        "selection_undated_count": 0,
        "returned_undated_count": 0,
        "important_count": 8,
        "other_count": 0,
        "important_undated_count": 0,
        "other_undated_count": 0,
        "display_truncated_count": 3,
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


def test_cross_fund_merge_does_not_refill_slots_or_recompute_saved_n(
    monkeypatch, tmp_path
):
    codes = ["510300", "510500"]
    candidates = {
        code: [
            {
                "stock_code": code,
                "exchange": "sse",
                "type": "关联交易",
                "title": f"基金关联交易公告 {day}",
                "date": f"2026-11-{day:02d}",
                "url": f"https://example.test/shared/{day}.pdf",
            }
            for day in range(1, 9)
        ]
        for code in codes
    }
    fetcher = AnnouncementFetcher({})
    read = Mock(side_effect=lambda code, *args, **kwargs: deepcopy(candidates[code]))
    monkeypatch.setattr(fetcher, "_fetch_fund_disclosures", read)
    selected = fetcher.get_recent_important_announcements(
        codes, 200, 420, as_of="2026-11-09"
    )
    assert read.call_count == 2
    for code in codes:
        assert [r["date"] for r in selected[code]] == [
            f"2026-11-{d:02d}" for d in (8, 7, 6, 5, 4)
        ]
        state = fetcher.announcement_diagnostics[code]
        assert (
            state["display_candidate_count"],
            state["returned_count"],
            state["display_truncated_count"],
        ) == (8, 5, 3)
    session = session_fixture(tmp_path)
    session.created_at = "2026-11-09"
    session.announcements = selected
    session.announcement_diagnostics = fetcher.announcement_diagnostics
    before = deepcopy((selected, session.announcement_diagnostics))
    rows = build_daily_event_rows(selected, {}, None, as_of=session.created_at)
    assert [(r["date"], r["codes"]) for r in rows] == [
        (f"2026-11-{d:02d}", codes) for d in (8, 7, 6, 5, 4)
    ]
    outputs, _ = capture_outputs(monkeypatch, session)
    expected_notes = [
        f"{code} · 上交所：另有 3 条通过白名单、采集与展示窗口的公告，因条数上限未列入本次公告结果。"
        for code in codes
    ]
    assert (
        build_fund_announcement_notes(session.announcement_diagnostics)
        == expected_notes
    )
    for text in outputs.values():
        assert [text.count(note) for note in expected_notes] == [1, 1]
        for day in (1, 2, 3):
            assert f"https://example.test/shared/{day}.pdf" not in text
    assert read.call_count == 2
    assert (selected, session.announcement_diagnostics) == before


TRUNCATED = "520550 · 上交所：另有 3 条通过白名单、采集与展示窗口的公告，因条数上限未列入本次公告结果。"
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
        {"selection_count_version": None},
        {"selection_count_version": "unknown"},
        {"display_cutoff": "2026-08-04"},
        {"display_lookback_months": True},
        {"display_candidate_count": 9},
        {"display_excluded_count": -1},
        {"display_truncated_count": 4},
        {"selection_branch": "other"},
        {"selection_duplicate_count": 1},
        {"selection_limit": True},
        {"undated_candidate_count": None},
        {"undated_candidate_count": 1},
        {"important_undated_count": 1},
        {"other_undated_count": 1},
        {"selection_undated_count": 1},
        {"returned_undated_count": 1},
        {"display_invalid_date_count": 1},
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


def test_security_failure_reaches_readiness_and_every_channel(monkeypatch, tmp_path):
    session = session_fixture(tmp_path)
    session.config["stocks"] = ["NVDA"]
    session.stocks_data = {"NVDA": {}}
    session.report_quote_quality = {"quotes": {"NVDA": {"quote_status": "last_close"}}}
    session.announcement_diagnostics = {
        "NVDA": {"scope": "security", "available": False, "error": "private payload"}
    }
    readiness = report_data_readiness(session)
    assert readiness["status"] == "not_ready"
    assert list(readiness["announcement_issues"]) == ["NVDA"]
    outputs, _ = capture_outputs(monkeypatch, session)
    for text in outputs.values():
        assert "NVDA" in text and "公告采集失败" in text
        assert "private payload" not in text
    session.announcement_diagnostics["NVDA"] = {
        "scope": "security",
        "available": None,
        "status": "selection_only",
    }
    assert report_data_readiness(session)["status"] == "ready"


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
    # This is an old pre-display snapshot, not a v1 selection diagnostic.
    session.announcement_diagnostics["520550"].pop("selection_count_version")
    outputs, _ = capture_outputs(monkeypatch, session)
    for text in outputs.values():
        assert "另有" not in text
        assert "2024-01-01" not in text
        assert "覆盖不完整" not in text
    # A complete saved v1 diagnostic remains authoritative even if the saved
    # visible list is empty; renderers must not infer counts from visible rows.
    session.announcements = {}
    session.announcement_diagnostics = {"520550": successful()}
    outputs, _ = capture_outputs(monkeypatch, session)
    assert all(TRUNCATED in text for text in outputs.values())


def test_old_session_uses_saved_window_diagnostics_not_current_configuration(
    monkeypatch, tmp_path
):
    session = session_fixture(tmp_path)
    session.config["report"] = {"events": {"announcement_lookback_months": 2}}
    session.announcement_diagnostics = {"520550": successful()}
    snapshot = deepcopy(session.announcement_diagnostics)
    saved_config = deepcopy(session.config)
    # A notifier instantiated with a different/current configuration must not
    # recompute the saved truncation count using that window or today's clock.
    current_config = deepcopy(session.config)
    current_config["report"]["events"]["announcement_lookback_months"] = 24
    outputs, _ = capture_outputs(monkeypatch, session, current_config)
    assert all(TRUNCATED in text for text in outputs.values())
    assert session.announcement_diagnostics == snapshot
    assert session.config == saved_config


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


# Full outputs include the TEK report title/footer and responsive email with
# the missing-attachment notice. PDF hashes cover rendered source only.
LEGACY_HASHES = {
    False: {
        "pdf": "6f0c7d39af5cc0795aff4abd2f55f657ba46745272d65f2979cfdc4e4a873133",
        "email": "72990848504c6c8a7b1e6316001f31cb58e86400a66e0b2ecf675d6340fa0f46",
        "feishu": "ccce6ecb8da346cb3cd9ef60e761cad4dfb960c3da117bd4bd35d69e304d26cd",
        "telegram": "cd91d5ba2fac00f1995489888fd96627f292e849a02633449e4372fc7bea40c3",
    },
    True: {
        "pdf": "2f1ff4c6482773faf305c52d94cd079fbea6d0c6b2ee2a77096b296575252158",
        "email": "16b8d64bde54a89e8650769dd6c14fc1705919801e0dd63bcc9cf7323ddca215",
        "feishu": "7bc2d31abfe4fc92ff42ca612960089b858341c70bd7714a6a75b2e3782b2fd1",
        "telegram": "155f66fcb5db00d70af101cb6a40357091f860a8bdf887b10dbeda3e8e5ca81b",
    },
}


@pytest.mark.parametrize("with_events", [False, True])
@pytest.mark.parametrize("diagnostics_present", [False, True])
def test_legacy_session_outputs_match_complete_round4_snapshots(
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
            ["520550"], 7, 420, as_of=session.created_at
        )
        assert session.announcement_diagnostics == source_diagnostics
        source_diagnostics["520550"]["truncated_count"] = 99
        assert session.announcement_diagnostics["520550"]["truncated_count"] == 3
    else:
        collector.get_recent_important_announcements.assert_not_called()
        assert getattr(session, "announcement_diagnostics", None) is None
