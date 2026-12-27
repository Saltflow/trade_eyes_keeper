"""Every daily channel shows the same events and truthful readiness status."""

import hashlib
import html
import json
import re
import socket
import tempfile
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from bs4 import BeautifulSoup

from src.data.announcement_fetcher import AnnouncementFetcher
from src.notification.daily_pdf import generate_daily_pdf
from src.notification.email_notifier import EmailNotifier
from src.notification.feishu_notifier import FeishuNotifier
from src.notification.report_builders import (
    build_daily_event_rows,
    build_fund_announcement_notes,
    daily_event_display_rows,
    group_daily_event_rows,
    report_data_readiness,
)
from src.notification.telegram_notifier import TelegramNotifier
from tests.notification.test_fund_announcement_coverage import capture_outputs


@pytest.fixture(autouse=True)
def offline_event_rendering(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def forbidden(*args, **kwargs):
        pytest.fail("event rendering must not contact providers or transports")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


def assert_four_event_outputs(monkeypatch, sample, tmp_path):
    """Compare full ordered display rows and the complete link set per channel."""

    def _esc(value):
        # Expected TeX protocol, kept independent of the nested renderer helper.
        return str(value).translate(
            str.maketrans(
                {
                    "\\": r"\textbackslash{}",
                    "&": r"\&",
                    "%": r"\%",
                    "#": r"\#",
                    "$": r"\$",
                    "_": r"\_",
                    "{": r"\{",
                    "}": r"\}",
                    "~": r"\textasciitilde{}",
                    "^": r"\textasciicircum{}",
                }
            )
        )

    frame = pd.DataFrame(sample["stock_data"])
    config = deepcopy(sample.get("config", {}))
    config["email"] = {"archive_dir": str(tmp_path / "archive")}
    session = SimpleNamespace(
        config=config,
        created_at=sample["as_of"],
        announcements=sample["announcements"],
        placements=sample.get("placements", {}),
        dividend_events=sample.get("dividend_events", []),
        get_all_dataframe=lambda: frame,
    )
    before = deepcopy(sample)
    rows = build_daily_event_rows(
        session.announcements,
        session.placements,
        frame,
        session.dividend_events,
        as_of=session.created_at,
        config=config,
    )
    displays = [d for row in rows for d in daily_event_display_rows(row)]
    lines = [d["date"] + " · " + d["detail"] for d in displays]
    links = {link["url"] for d in displays for link in d["source_links"]}
    outputs, _ = capture_outputs(monkeypatch, session)
    soup = BeautifulSoup(outputs["email"], "html.parser")
    section = soup.select_one(".events-section")
    assert section.select(".event-market, .event-instrument") == []
    actual_html = []
    for row in section.select(".event-row"):
        sources = row.select_one(".event-sources")
        if sources:
            sources.extract()
        actual_html.append(row.get_text())
    assert actual_html == lines
    # Read links from a fresh parse because the plain-text assertion removed them.
    assert {a["href"] for a in soup.select(".events-section a")} == set()
    assert {
        a["href"]
        for a in BeautifulSoup(outputs["email"], "html.parser").select(
            ".events-section a"
        )
    } == links
    count = sum(len(row.get("members") or [row]) for row in rows)
    assert section.select_one(".section-count").get_text() == f"{count}份事项"
    tex = (
        outputs["pdf"]
        .split(r"\toprule 日期 & 详情 \\ \midrule\endhead", 1)[1]
        .split(r"\bottomrule", 1)[0]
    )
    tex_lines = [line for line in tex.splitlines() if " & " in line]
    expected_tex = []
    for d in displays:
        detail = _esc(d["detail"])
        for link in d["source_links"]:
            label = "原文" + (f" · {link['ref']}" if link["ref"] else "")
            detail += r"\newline\href{" + _esc(link["url"]) + "}{" + _esc(label) + "}"
        expected_tex.append(_esc(d["date"]) + " & " + detail + r" \\")
    assert tex_lines == expected_tex
    assert {u for u, _ in re.findall(r"\\href\{([^{}]*)\}\{([^{}]*)\}", tex)} == {
        _esc(u) for u in links
    }
    assert "\r" not in outputs["pdf"]
    for channel in ("feishu", "telegram"):
        rendered = html.unescape(outputs[channel]).splitlines()
        assert [
            line
            for line in rendered
            if re.match(r"^(?:\d{4}-\d{2}-\d{2}|日期待确认) · ", line)
        ] == lines
        assert {
            line.split("：", 1)[1]
            for line in rendered
            if line.startswith("原文") and "：" in line
        } == links
    assert sample == before
    return rows, outputs


def test_real_601985_legal_title_and_distribution_keep_exact_four_channel_categories(
    monkeypatch, tmp_path
):
    root = Path(__file__).parents[1] / "fixtures/report_fixes/display"
    raw = (root / "production-extracted.json").read_bytes()
    manifest = json.loads((root / "manifest.json").read_text("utf-8"))
    assert (
        hashlib.sha256(raw).hexdigest()
        == manifest["files"]["production-extracted.json"]["sha256"]
    )
    records = [
        r
        for r in json.loads(raw)["records"]
        if r["code"] == "601985" and r["record_kind"] == "ordinary_announcement"
    ]
    implementation = "中国核电：2026年半年度权益分派实施公告"
    legal = "中国核电：北京市中伦律师事务所关于中国核能电力股份有限公司差异化分红事项的法律意见书"
    assert [r["title"] for r in records] == [implementation, legal]
    assert [(r["date"], r["production_category"]) for r in records] == [
        ("2026-10-16", "分红派息"),
        ("2026-10-16", "分红派息"),
    ]
    # The REIT title is an explicit boundary example, not a newly acquired source.
    audit = "华夏基础设施证券投资基金2025年年度审计报告"
    sample = {
        "as_of": "2026-12-02",
        "stock_data": [{"stock_code": "601985", "stock_name": "中国核电"}],
        "announcements": {
            "601985": [{k: r[k] for k in ("date", "title", "url")} for r in records],
            "508091": [
                {
                    "date": "2026-11-03",
                    "title": audit,
                    "url": "https://example.test/audit.pdf",
                }
            ],
        },
    }
    rows, outputs = assert_four_event_outputs(monkeypatch, sample, tmp_path)
    expected = [("财报业绩", audit), ("分红派息", implementation), ("其他", legal)]
    assert [(r["category_label"], r["title"]) for r in rows] == expected
    assert [(r["code"], r["category"], r["priority"]) for r in rows] == [
        ("508091", 1, 3),
        ("601985", 2, 3),
        ("601985", 5, 3),
    ]
    section = BeautifulSoup(outputs["email"], "html.parser").select_one(
        ".events-section"
    )
    assert [h.get_text() for h in section.select(".event-category")] == [
        label for label, _ in expected
    ]
    for heading, (label, title) in zip(section.select(".event-category"), expected):
        rendered = heading.find_next_sibling(class_="event-row")
        rendered.select_one(".event-sources").extract()
        assert rendered.get_text() == next(
            d["date"] + " · " + d["detail"]
            for r in rows
            for d in daily_event_display_rows(r)
            if r["title"] == title
        )
    tex = (
        outputs["pdf"]
        .split(r"\toprule 日期 & 详情 \\ \midrule\endhead", 1)[1]
        .split(r"\bottomrule", 1)[0]
    )
    assert re.findall(r"\\textbf\{([^{}]+)\}", tex) == [label for label, _ in expected]
    for index, (label, title) in enumerate(expected):
        part = tex.split(r"\textbf{" + label + "}", 1)[1].split(r"\rowcolor", 1)[0]
        assert [part.count(t) for _, t in expected] == [
            int(i == index) for i in range(3)
        ]
    for channel in ("feishu", "telegram"):
        lines = html.unescape(outputs[channel]).splitlines()
        assert [line for line in lines if line in {label for label, _ in expected}] == [
            label for label, _ in expected
        ]
        for label, title in expected:
            assert lines[lines.index(label) + 1].endswith(" · " + title)


def test_legal_display_override_preserves_collection_window_selection_and_n(
    monkeypatch, tmp_path
):
    fetcher = AnnouncementFetcher({})
    items = [
        {
            "stock_code": "508091",
            "exchange": "sse",
            "date": f"2026-11-{day:02d}",
            "title": f"基金收益分配事项的法律意见书 {day}",
            "url": f"https://example.test/legal/{day}",
        }
        for day in range(1, 9)
    ]
    calls = []

    def read(*args, **kwargs):
        calls.append((args, kwargs))
        return deepcopy(items)

    monkeypatch.setattr(fetcher, "_fetch_fund_disclosures", read)
    selected = fetcher.get_recent_important_announcements(
        ["508091"], 7, 420, as_of="2026-12-02"
    )
    assert len(calls) == 1
    assert [r["date"] for r in selected["508091"]] == [
        f"2026-11-{d:02d}" for d in (8, 7, 6, 5, 4)
    ]
    diagnostics = fetcher.announcement_diagnostics
    state = diagnostics["508091"]
    assert (
        state["display_candidate_count"],
        state["important_count"],
        state["returned_count"],
        state["display_truncated_count"],
    ) == (8, 8, 5, 3)
    before = deepcopy((selected, diagnostics))
    rows = build_daily_event_rows(selected, {}, None, as_of="2026-12-02")
    assert [(r["category"], r["title"], r["url"]) for r in rows] == [
        (5, r["title"], r["url"]) for r in selected["508091"]
    ]
    session = SimpleNamespace(
        config={"email": {"archive_dir": str(tmp_path / "archive")}},
        created_at="2026-12-02",
        announcements=selected,
        announcement_diagnostics=diagnostics,
        placements={},
        dividend_events=[],
        get_all_dataframe=lambda: pd.DataFrame([{"stock_code": "508091"}]),
    )
    note = "508091 · 上交所：另有 3 条通过白名单、采集与展示窗口的公告，因条数上限未列入本次公告结果。"
    assert build_fund_announcement_notes(diagnostics) == [note]
    outputs, _ = capture_outputs(monkeypatch, session)
    assert [body.count(note) for body in outputs.values()] == [1, 1, 1, 1]
    assert (selected, diagnostics) == before
    assert len(calls) == 1


@pytest.mark.parametrize(
    "fixture,amounts",
    [
        ("production-date-replay.json", ["USD 0.117", "SGD 0.1314"]),
        ("c38u-history-2026-08-18.json", ["SGD 0.0204"]),
        ("c38u-history-2026-08-19.json", ["SGD 0.0204"]),
    ],
)
def test_real_source_replays_keep_four_outputs_order_precision_and_all_links(
    monkeypatch, tmp_path, fixture, amounts
):
    root = Path(__file__).parents[1] / "fixtures/report_fixes/display"
    manifest = json.loads((root / "manifest.json").read_text("utf-8"))
    raw = (root / fixture).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == manifest["files"][fixture]["sha256"]
    sample = json.loads(raw)
    rows, outputs = assert_four_event_outputs(monkeypatch, sample, tmp_path)
    for text in outputs.values():
        for amount in amounts:
            assert amount in text
    # Exact source linkage is checked against input evidence, not just row output.
    for event in sample["dividend_events"]:
        row = next(r for r in rows if r["code"] == event["code"] and r["priority"] < 2)
        expected_urls = set(
            event.get("source_urls")
            or ([event["source_url"]] if event.get("source_url") else [])
        )
        assert {link["url"] for link in row["source_links"]} == expected_urls
        assert {link["ref"] for link in row["source_links"] if link["ref"]} == set(
            event.get("component_refs", [])
        )
    if fixture == "production-date-replay.json":
        dividend_rows = [
            row for row in rows if row["priority"] == 3 and row["category"] == 2
        ]
        # The original archive's 12-02 date is NetEase's ex-date, not a
        # disclosure date. Its ordinary notice is dated 11-19.
        assert [(r["date"], r["code"]) for r in dividend_rows] == [
            ("2026-11-30", "G3B.SI"),
            ("2026-11-26", "508091"),
            ("2026-11-19", "09999"),
            ("2026-11-11", "159209"),
            ("2026-11-11", "520550"),
            ("2026-10-29", "01339"),
            ("2026-10-26", "000958"),
            ("2026-10-19", "159209"),
            ("2026-10-19", "520550"),
        ]
        assert (rows[0]["date"], rows[0]["code"], rows[0]["kind"]) == (
            "2026-12-02",
            "09999",
            "已除权未派息",
        )
        assert {row["market"] for row in dividend_rows} == {"a_share", "hk", "sg"}
        assert [r["date"] for r in dividend_rows] == sorted(
            (r["date"] for r in dividend_rows), reverse=True
        )
    else:
        assert len(rows[0]["source_links"]) == 3


@pytest.mark.parametrize(
    "fixture",
    [
        "synthetic_same_document.json",
        "production_distinct_documents.json",
    ],
)
def test_cross_fund_evidence_replays_in_all_four_outputs(
    monkeypatch, tmp_path, fixture
):
    root = Path(__file__).parents[1] / "fixtures/report_fixes/cross_fund"
    manifest = json.loads((root / "manifest.json").read_text("utf-8"))
    raw = (root / fixture).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == manifest["files"][fixture]
    sample = json.loads(raw)
    rows, _ = assert_four_event_outputs(monkeypatch, sample, tmp_path)
    if fixture == "synthetic_same_document.json":
        assert (
            sample["evidence_kind"]
            == "synthetic_directory_duplicates_not_official_acquisition"
        )
        # Full original constructed directory records must match the replay input.
        assert sample["announcements"] == {
            r["SECURITY_CODE"]: [
                {
                    "date": r["SSEDATE"],
                    "title": r["TITLE"],
                    "url": r["URL"],
                    "stock_code": r["SECURITY_CODE"],
                    "exchange": "sse",
                    "type": "关联交易",
                }
            ]
            for r in sample["raw_directory_rows"]
        }
        assert len(rows) == 1
        assert rows[0]["codes"] == ["508091", "510300", "510500"]
        assert rows[0]["names"] == {
            "508091": "合成REIT丙",
            "510300": "合成基金甲",
            "510500": "合成基金乙",
        }
        assert daily_event_display_rows(rows[0]) == [
            {
                "date": "2026-12-01",
                "detail": "A股 · 508091/510300/510500 · 合成REIT丙/合成基金甲/合成基金乙 · 合成管理人关于旗下基金关联交易的公告（构造样本）",
                "source_links": [
                    {"url": sample["raw_directory_rows"][0]["URL"], "ref": ""}
                ],
            }
        ]
        assert "members" not in rows[0]
    else:
        source = Path(__file__).parents[2] / sample["extracted_source"].replace(
            "\\", "/"
        )
        assert (
            hashlib.sha256(source.read_bytes()).hexdigest()
            == sample["extracted_source_sha256"]
        )
        original = json.loads(source.read_text("utf-8"))
        assert sample["source"] == original["source"]
        assert sample["raw_records"] == [
            r
            for r in original["records"]
            if r["code"] in {"510300", "510500", "588510"}
        ]
        assert sorted(
            (r["code"], r["date"], r["title"], r["url"]) for r in rows
        ) == sorted(
            (r["code"], r["date"], r["title"], r["url"]) for r in sample["raw_records"]
        )
        # The archive supplies title/date/URL, not provider classification fields.
        # Preserve the round-4 classifier and its category-then-date order.
        assert [(r["category"], r["code"]) for r in rows] == [
            (0, "510500"),
            (5, "588510"),
            (5, "510300"),
        ]
        assert all("codes" not in r and "members" not in r for r in rows)
    assert sum(len(r.get("members") or [r]) for r in rows) == (
        1 if fixture.startswith("synthetic") else 3
    )


def test_shared_document_counts_once_while_routine_counts_each_member(
    monkeypatch, tmp_path
):
    path = (
        Path(__file__).parents[1]
        / "fixtures/report_fixes/cross_fund/synthetic_same_document.json"
    )
    sample = json.loads(path.read_text("utf-8"))
    sample["announcements"]["00700"] = [
        {"title": "翌日披露股份购回", "date": day, "url": f"https://example.test/{day}"}
        for day in ("2026-11-29", "2026-12-01")
    ]
    rows, outputs = assert_four_event_outputs(monkeypatch, sample, tmp_path)
    assert len(rows) == 2
    assert [(r["code"], len(r.get("members") or [r])) for r in rows] == [
        ("508091", 1),
        ("00700", 2),
    ]
    assert "members" not in rows[0]
    assert "codes" not in rows[1]
    assert [r["date"] for r in rows[1]["members"]] == ["2026-12-01", "2026-11-29"]
    section = BeautifulSoup(outputs["email"], "html.parser").select_one(
        ".events-section"
    )
    assert section.select_one(".section-count").get_text() == "3份事项"


def test_every_priority_group_mixes_markets_by_date_and_places_unknown_last(
    monkeypatch, tmp_path
):
    # Explicit synthetic boundary records, separate from real replay fixtures.
    order = [
        ("G3B.SI", "2026-12-02"),
        ("00700", "2026-11-25"),
        ("601088", "2026-10-19"),
        ("BRK.B", ""),
    ]
    sample = {
        "as_of": "2026-12-02",
        "stock_data": [],
        "announcements": {},
        "placements": {},
        "dividend_events": [],
    }
    for code, day in reversed(order):
        sample["announcements"][code] = [
            {
                "date": day,
                "title": "分红公告",
                "url": f"https://example.test/{code}/notice",
            }
        ]
        sample["placements"][code] = {"unlock_date": day}
        for status in ("未除权", "已除权未派息"):
            sample["dividend_events"].append(
                {
                    "code": code,
                    "ex_date": day,
                    "status": status,
                    "cash_per_share": 0.117,
                    "currency": "USD",
                }
            )
    rows, _ = assert_four_event_outputs(monkeypatch, sample, tmp_path)
    assert len(rows) == 16
    assert [
        (group["category"], [(r["code"], r["date"]) for r in group["rows"]])
        for group in group_daily_event_rows(rows)
    ] == [
        (label, order) for label in ("已除权未派息", "未除权", "未解禁定增", "分红派息")
    ]


def test_amount_precision_special_characters_and_legacy_single_link(
    monkeypatch, tmp_path
):
    sample = {
        "as_of": "2026-12-02",
        "announcements": {},
        "stock_data": [{"stock_code": "00728", "stock_name": r"公司_A & 5% $ <名称>"}],
        "dividend_events": [
            {
                "code": "00728",
                "status": "未除权",
                "ex_date": "2026-12-03",
                "currency": "HKD",
                "cash_per_share": Decimal("0.185633000"),
                "source_url": "https://example.test/source_a?x=1&y=2",
            },
            {
                "code": "09999",
                "status": "未除权",
                "ex_date": "2026-12-02",
                "currency": "USD",
                "cash_per_share": Decimal("0.117000"),
            },
            {
                "code": "G3B.SI",
                "status": "未除权",
                "ex_date": "2026-12-02",
                "currency": "SGD",
                "cash_per_share": Decimal("0.123456789012345678901"),
            },
        ],
    }
    rows, outputs = assert_four_event_outputs(monkeypatch, sample, tmp_path)
    assert rows[0]["source_links"] == [
        {"url": sample["dividend_events"][0]["source_url"], "ref": ""}
    ]
    for text in outputs.values():
        assert "HKD 0.185633 ·" in text
        assert "USD 0.117 ·" in text
        assert "SGD 0.123456789012345678901 ·" in text
    assert r"公司\_A \& 5\% \$ <名称>" in outputs["pdf"]


@pytest.fixture
def session():
    frame = pd.DataFrame([{"stock_code": "601088", "stock_name": "中国神华"}])
    return SimpleNamespace(
        # Keep the Oct 21 announcement inside the report's two-month window.
        created_at="2026-10-22",
        config={"stocks": ["601088"]},
        stocks_data={"601088": object()},
        errors=[],
        evaluation_reports={},
        reference_portfolio_status={},
        announcements={
            "601088": [
                {
                    "date": "2026-10-21",
                    "title": "权益分派实施公告",
                    "url": "https://example.invalid/notice?a=1&b=2",
                }
            ]
        },
        placements={},
        dividend_events=[
            {
                "code": "601088",
                "status": "未除权",
                "ex_date": "2026-10-26",
                "payment_date": "2026-10-26",
                "cash_per_share": 0.98,
                "currency": "CNY",
            }
        ],
        signal_scan=SimpleNamespace(alerts=[], group_outcomes={}),
        get_all_dataframe=lambda: frame,
        get_alerts_as_dicts=list,
    )


def pdf_source(monkeypatch, session):
    monkeypatch.setattr(
        "src.notification.daily_pdf._converter_probe_preamble", lambda: ""
    )
    captured = []

    def compile_stub(args, **_kwargs):
        path = Path(args[-1])
        if args[0] == "xelatex":
            captured.append(path.read_text("utf-8"))
            path.with_suffix(".xdv").write_bytes(b"current-pass XDV")
        else:
            assert args[0] == "xdvipdfmx"
            Path(args[args.index("-o") + 1]).write_bytes(b"%PDF-unit-test")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr("subprocess.run", compile_stub)
    result = generate_daily_pdf(
        session,
        session.get_all_dataframe(),
        get_server_info=lambda: {"hostname": "test"},
    )
    assert result == b"%PDF-unit-test"
    return captured[-1]


def test_pdf_shows_implementation_notice_and_payment_dates(monkeypatch, session):
    tex = pdf_source(monkeypatch, session)
    assert "权益分派实施公告" in tex
    assert "除权 2026-10-26" in tex and "派息 2026-10-26" in tex
    assert "CNY 0.98 · " in tex
    assert "CNY 0.9800" not in tex
    assert "\\VAR{" not in tex
    assert "\r" not in tex


def test_pdf_includes_hk_announcements_alongside_a_shares(monkeypatch, session):
    session.announcements["00700"] = [
        {
            "date": "2026-10-21",
            "title": "截至六月三十日止六個月業績公佈",
            "url": "https://www1.hkexnews.hk/listedco/notice_c.pdf",
            "exchange": "hkex",
        }
    ]
    tex = pdf_source(monkeypatch, session)
    assert "权益分派实施公告" in tex
    assert "截至六月三十日止六個月業績公佈" in tex
    assert "00700" in tex


@pytest.mark.parametrize("final_pass_fails", [False, True])
def test_pdf_keeps_cross_reference_pass_without_duplicate_pdf_conversion(
    monkeypatch, session, final_pass_fails
):
    monkeypatch.setattr(
        "src.notification.daily_pdf._converter_probe_preamble", lambda: ""
    )
    commands = []

    def compile_stub(args, **_kwargs):
        commands.append(args)
        directory = Path(args[-1]).parent
        if len(commands) == 1:
            (directory / "report.aux").write_text("resolved-references", "utf-8")
        else:
            assert (directory / "report.aux").read_text("utf-8") == (
                "resolved-references"
            )
        failed = len(commands) == 2 and final_pass_fails
        if args[0] == "xelatex" and not failed:
            (directory / "report.xdv").write_bytes(b"current-pass XDV")
        elif args[0] == "xdvipdfmx":
            assert "-q" in args and "-E" in args
            Path(args[args.index("-o") + 1]).write_bytes(b"%PDF-final-pass")
        return SimpleNamespace(returncode=int(failed), stderr="fixture failure")

    monkeypatch.setattr("subprocess.run", compile_stub)
    result = generate_daily_pdf(
        session,
        session.get_all_dataframe(),
        get_server_info=dict,
    )
    assert len(commands) == (2 if final_pass_fails else 3)
    assert "-no-pdf" in commands[0] and "-no-pdf" in commands[1]
    if not final_pass_fails:
        assert commands[2][0] == "xdvipdfmx"
    assert result == (None if final_pass_fails else b"%PDF-final-pass")


def test_pdf_escapes_untrusted_announcement_tex(monkeypatch, session):
    session.announcements["601088"][0]["title"] = r"5% & {\input{ignored}}"
    tex = pdf_source(monkeypatch, session)
    assert r"\input{ignored}" not in tex
    assert r"5\% \& \{\textbackslash{}input\{ignored\}\}" in tex


@pytest.mark.parametrize("kind", ["feishu", "telegram"])
def test_daily_messages_include_events_but_alert_only_keeps_scope(
    monkeypatch, session, kind
):
    notifier = FeishuNotifier({}) if kind == "feishu" else TelegramNotifier({})
    sent = []

    def capture(title, body, **_kwargs):
        sent.append((title, body))
        return {"status": "sent"}

    monkeypatch.setattr(notifier, "_send", capture)
    notifier.send_daily_report_from_session(session)
    body = "\n".join(row[1] for row in sent)
    assert "权益分派实施公告" in body and "派息 2026-10-26" in body
    sent.clear()
    notifier.send_from_session(session)
    assert any("派息 2026-10-26" in row[1] for row in sent)


def test_event_rows_keep_finite_missing_amounts_and_safe_links(session):
    session.placements = {"000001": {"issue_num": 1e8, "issue_price": None}}
    rows = build_daily_event_rows(
        session.announcements,
        session.placements,
        session.get_all_dataframe(),
        session.dividend_events,
        as_of=session.created_at,
    )
    assert len(rows) == 3
    assert rows[0]["kind"] == "未除权"
    placement = next(row for row in rows if row["kind"] == "未解禁定增")
    assert "1.00亿股" in placement["title"]
    assert "定增价 —" in placement["title"]
    assert (
        next(row for row in rows if row["url"])["url"]
        == "https://example.invalid/notice?a=1&b=2"
    )


@pytest.mark.parametrize("channel", ["rows", "email", "pdf", "feishu", "telegram"])
def test_pending_items_stay_pinned_before_categorized_notices(
    monkeypatch, session, tmp_path, channel
):
    session.created_at = "2026-11-04"
    session.dividend_events.append(
        {
            "code": "601088",
            "status": "已除权未派息",
            "ex_date": "2026-09-01",
            "payment_date": "2026-11-06",
            "cash_per_share": 0.1234,
        }
    )
    session.placements = {"601088": {"unlock_date": "2028-01-10"}}
    for title in ("重大资产重组公告", "第三季度报告", "股份回购公告"):
        session.announcements["601088"].append(
            {
                "date": "2026-11-03",
                "title": title,
                "url": "https://example.invalid/" + title,
            }
        )
    expected = [
        "已除权未派息",
        "未除权",
        "未解禁定增",
        "重组并购与重大事项",
        "财报业绩",
        "分红派息",
        "股权融资与解禁",
    ]
    frame = session.get_all_dataframe()
    if channel == "rows":
        rows = build_daily_event_rows(
            session.announcements,
            session.placements,
            frame,
            session.dividend_events,
            as_of=session.created_at,
        )
        assert [group["category"] for group in group_daily_event_rows(rows)] == expected
        assert [row["kind"] for row in rows[:3]] == expected[:3]
        return
    if channel == "email":
        body = EmailNotifier({"email": {"archive_dir": str(tmp_path)}})
        body = body._build_daily_events_section(
            session.announcements,
            session.placements,
            frame,
            session.dividend_events,
            report_as_of=session.created_at,
        )
    elif channel == "pdf":
        body = pdf_source(monkeypatch, session)
    else:
        notifier = FeishuNotifier({}) if channel == "feishu" else TelegramNotifier({})
        sent = []
        monkeypatch.setattr(
            notifier,
            "_send",
            lambda title, body, **kwargs: sent.append(body) or {"status": "sent"},
        )
        notifier.send_daily_report_from_session(session)
        body = "\n".join(sent)
    positions = [body.index(label) for label in expected]
    assert positions == sorted(positions)
    assert "0.1234" in body and "2028-01-10" in body
    assert all(item["title"] in body for item in session.announcements["601088"])


def test_readiness_reuses_execution_contract_for_missing_and_failed_data(session):
    session.config["stocks"].append({"code": "00700"})
    session.errors = ["source unavailable"]
    result = report_data_readiness(session)
    assert result["status"] == "not_ready"
    assert result["missing_codes"] == ["00700"]
    assert result["error_count"] == 1
