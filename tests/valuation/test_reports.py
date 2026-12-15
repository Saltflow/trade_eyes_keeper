"""Single-package stock report acceptance. No network or external recipient."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from unittest.mock import Mock
from uuid import uuid4

import pytest
import requests
from pypdf import PdfReader

from src.interactive.valuation_confirmation import digest, protect_ingress
from src.notification.valuation_delivery import send_part
from src.valuation import Rejected
from src.valuation.artifacts import RETENTION, sha
from src.valuation.report_view import build_view
from src.valuation.reports import TTL, VALIDATOR, scope_for

SCOPE = scope_for("chat", "alice")


@pytest.fixture
def service(jobs, monkeypatch, now):
    for name in ("artifacts", "reports"):
        monkeypatch.setattr(f"src.valuation.{name}.utcnow", lambda: now)
    api = jobs.reports
    api.allowed = lambda chat: True
    api.transport = Mock(return_value={"status": "delivered", "message_id": "mock"})
    reply = jobs.query(SCOPE, "req", {"op": "get", "symbols": ["601318"]}, "query")
    api.key = reply["data"]["items"][0]["snapshot_id"]
    return api


def prepare(service, **extra):
    return service.query(
        "chat",
        "alice",
        "draft",
        {"op": "prepare", "snapshot_id": service.key, **extra},
        "r",
    )


def preview(service, key, **extra):
    return service.query(
        "chat",
        "alice",
        uuid4().hex,
        {"op": "resend_preview", "report_id": key, **extra},
        "r",
    )["data"]


@pytest.fixture
def archived(service, monkeypatch):
    def render(view, folder, *args):
        (folder / "report.html").write_text("html")
        (folder / "report.pdf").write_bytes(b"fixture")
        (folder / "scenario.png").write_bytes(b"image")
        (folder / "preview.png").write_bytes(b"thumbnail")

    monkeypatch.setattr("src.valuation.renderer.render", render)
    reply = prepare(service)
    assert reply["state"] == "requires_confirmation", reply
    return reply["data"]


def test_real_pdf_and_manifest(service):
    reply = prepare(service)
    if reply["state"] in ("queued", "running"):
        service.runtime.wait(reply["job_id"], timeout=60)
        reply = service.status(SCOPE, "followup", reply["job_id"], "r")
    assert reply["state"] == "requires_confirmation", reply
    data = reply["data"]
    manifest, files, _ = service.archive.read(SCOPE, data["report_id"])
    view = json.loads(files["view.json"])
    assert manifest["snapshot_id"] == service.key
    assert manifest["timing"]["render_seconds"] > 0
    assert len(view["panels"]) == 10
    assert all(p["source_paths"] and p["period"] and p["unit"] for p in view["panels"])
    assert view["panels"][1]["series"][1][1] == 154.5181729824904
    assert view["panels"][6]["missing_reason"] and "peers.png" not in files
    assert "sensitivity.png" not in files
    assert "preview.png" in files
    html = files["report.html"].decode()
    assert "max-width:640px" in html and "default-src 'none'" in html
    assert html.index("中国平安") < html.index("data:image/png") < html.index("图 02")
    assert "154.52" in html and "54.98" in html
    pdf = PdfReader(BytesIO(files["report.pdf"]))
    assert len(pdf.pages) > 1
    for page in pdf.pages:
        text = page.extract_text()
        assert "601318.SS" in text and service.key not in text
        assert "SHA-256" not in text and "envelope.json" not in text
    assert service.key == manifest["snapshot_id"]
    assert "中国平安" in pdf.pages[0].extract_text()
    # Object streams may be compressed. Require actual embedded font programs
    # on every page containing text, even when the PDF dictionary is deflated.
    for page in pdf.pages:
        programs = []
        for ref in page["/Resources"]["/Font"].values():
            font = ref.get_object()
            # Indexing resolves an indirect array in pypdf. dict.get does not.
            faces = [font]
            if "/DescendantFonts" in font:
                faces = font["/DescendantFonts"]
            for face in faces:
                descriptor = face.get_object().get("/FontDescriptor")
                if descriptor:
                    info = descriptor.get_object()
                    programs.extend(
                        info[key].get_data()
                        for key in ("/FontFile", "/FontFile2", "/FontFile3")
                        if key in info
                    )
        assert programs and all(programs)
    for item in data["attachments"]:
        assert item["sha256"] == sha(files[item["name"]])
        assert item["type"] != "html"
    service.transport.assert_not_called()


def test_us_source_and_model_assumptions_reach_cover(service, tmp_path):
    from src.valuation.renderer import html
    from src.valuation.reports import _validate_snapshot

    inputs = {}
    snapshot = _validate_snapshot(service.jobs, SCOPE, service.key, inputs)
    disclosure = "美股行情采用已收盘日线，不提供历史全收益。"
    inputs["envelope"]["caveats"].append({"code": "US_CLOSE", "user_text": disclosure})
    inputs["bundle"]["driver_model"].update(
        profile="statement", projections={"base": {"bridge": {"revenue_growth": 0.13}}}
    )
    view = build_view("r", snapshot, **inputs)
    assert disclosure in view["summary"] and "13.00%" in view["summary"]
    assert disclosure in html(view, tmp_path)


def test_one_point_refusal_and_text_escaping(service, tmp_path):
    from src.valuation.renderer import html
    from src.valuation.reports import _validate_snapshot

    inputs = {}
    snapshot = _validate_snapshot(service.jobs, SCOPE, service.key, inputs)
    snapshot["scenarios"] = {"base": snapshot["scenarios"]["base"]}
    inputs["markdown"] = "**业务** <script>bad()</script>"
    view = build_view("r", snapshot, **inputs)
    assert len(view["panels"][1]["series"]) == 1
    assert "缺少" in view["panels"][1]["missing_reason"]
    assert "&lt;script&gt;" in html(view, tmp_path)
    snapshot["gaps"] = ["not_comparable"]
    view = build_view("r", snapshot, **inputs)
    assert "无法估值" in view["summary"]
    assert not any(p["series"] for p in view["panels"][1:6])


@pytest.mark.parametrize("failure", ["font", "pdf", "snapshot"])
def test_render_fails_closed(service, monkeypatch, failure):
    if failure == "font":
        monkeypatch.setattr("src.valuation.charts.FONTS", [])
    elif failure == "pdf":
        monkeypatch.setattr(
            "src.valuation.renderer.print_pdf", Mock(side_effect=OSError)
        )
    else:
        service.key = "../not-a-snapshot"
    result = prepare(service)
    assert result["error"]["code"] == (
        "snapshot_invalid" if failure == "snapshot" else "render_failed"
    )
    assert service.archive.find(SCOPE, "601318.SS") == []
    service.transport.assert_not_called()


def test_confirm_and_history(service, archived, monkeypatch, now):
    token = archived["confirmation_token"]
    proof = sha(token.encode())
    with pytest.raises(Rejected):
        service.confirm("chat", "alice", "confirm", proof, "r")
    assert service.activate("chat", "alice", "draft", token)
    assert not service.activate("chat", "alice", "draft", token)
    for chat, sender, message in (
        ("chat", "alice", "draft"),
        ("other", "alice", "confirm"),
        ("chat", "bob", "confirm"),
    ):
        with pytest.raises(Rejected):
            service.confirm(chat, sender, message, proof, "r")
    args = {"op": "confirm_send", "confirmation_token": token}
    with pytest.raises(Rejected):
        service.query("chat", "alice", "confirm", args, "r")
    with ThreadPoolExecutor(2) as pool:
        results = list(
            pool.map(
                lambda m: service.query("chat", "alice", m, args, "r", digest=proof),
                ["one", "two"],
            )
        )
    assert results[0]["state"] == results[1]["state"] == "delivered", results
    assert results[0]["data"] == results[1]["data"]
    assert service.transport.call_count == 3
    assert {c.args[0] for c in service.transport.call_args_list} == {"chat"}
    assert {r["channel"] for r in results[0]["data"]["receipts"]} == {"feishu"}
    assert token not in str(service.store.list())
    key = archived["report_id"]
    args = {"op": "find", "symbol": "601318"}
    assert service.query("chat", "alice", "find", args, "r")["data"]["reports"][0][
        "available"
    ]
    assert not service.query("chat", "bob", "find", args, "r")["data"]["reports"]
    with pytest.raises(Rejected):
        service.query(
            "else", "alice", "resend", {"op": "resend_preview", "report_id": key}, "r"
        )
    monkeypatch.setattr("src.valuation.reports.utcnow", lambda: now + timedelta(days=1))
    service.jobs.runner.export = Mock(side_effect=AssertionError)
    service.jobs.runner.fingerprint = Mock(side_effect=AssertionError)
    second = service.query(
        "chat",
        "alice",
        "history",
        {"op": "resend_preview", "report_id": key, "include_html": True},
        "r",
    )["data"]
    assert second["date"] == archived["date"] and second["confirmation_token"] != token
    assert second["attachments"][:-1] == archived["attachments"]
    assert service.transport.call_count == 3
    assert service.activate("chat", "alice", "history", second["confirmation_token"])
    service.confirm(
        "chat", "alice", "resend", sha(second["confirmation_token"].encode()), "r"
    )
    assert service.transport.call_args.args[1] == "report.html"
    assert "历史重发" in service.transport.call_args_list[3].args[2]


def test_expiry_and_cleanup(service, archived, monkeypatch, now):
    token = archived["confirmation_token"]
    service.activate("chat", "alice", "draft", token)
    monkeypatch.setattr("src.valuation.reports.utcnow", lambda: now + TTL)
    assert (
        service.confirm("chat", "alice", "m", sha(token.encode()), "r")["state"]
        == "expired"
    )
    monkeypatch.setattr("src.valuation.artifacts.utcnow", lambda: now + RETENTION)
    with pytest.raises(Rejected, match="artifact_missing"):
        preview(service, archived["report_id"])
    assert not (service.archive.root / archived["report_id"]).exists()
    service.transport.assert_not_called()


@pytest.mark.parametrize("missing", [True, False])
def test_changed_after_display(service, archived, missing):
    token = archived["confirmation_token"]
    service.activate("chat", "alice", "draft", token)
    path = service.archive.root / archived["report_id"] / "report.pdf"
    if missing:
        path.unlink()
    else:
        path.write_bytes(b"changed")
    with pytest.raises(Rejected, match="artifact_missing"):
        service.confirm("chat", "alice", "m", sha(token.encode()), "r")
    assert not service.archive.find(SCOPE, "601318.SS")[0]["available"]
    service.transport.assert_not_called()


@pytest.mark.parametrize(
    ("state", "expected"),
    [("failed", "partial"), ("delivery_unknown", "delivery_unknown")],
)
def test_partial(service, archived, state, expected):
    token = archived["confirmation_token"]
    service.activate("chat", "alice", "draft", token)
    service.transport.side_effect = [
        {"status": "delivered", "message_id": "1"},
        {"status": "delivered", "message_id": "2"},
        {"status": state, "reason": "mock"},
    ]
    result = service.confirm("chat", "alice", "m", sha(token.encode()), "r")
    assert result["state"] == expected
    assert result["data"]["receipts"][-1]["reason"] == "mock"


@pytest.mark.parametrize("kind", ["report.pdf", "scenario.png"])
@pytest.mark.parametrize(
    "response",
    [
        requests.Timeout(),
        {"code": 0, "data": {}},
        {"code": 10},
        {"code": 0, "data": {"message_id": "om"}},
    ],
)
def test_upload_is_not_delivery(monkeypatch, kind, response):
    upload = Mock(status_code=200)
    upload.json.return_value = {"code": 0, "data": {"file_key": "f", "image_key": "i"}}
    reply = Mock(status_code=200)
    reply.json.return_value = response
    post = Mock(
        side_effect=[upload, response if isinstance(response, Exception) else reply]
    )
    monkeypatch.setattr("requests.post", post)
    record = Mock()
    app = Mock()
    app.get_tenant_token.return_value = "mock"
    result = send_part(app, "https://invalid", "chat", kind, b"test", record)
    assert record.call_args.kwargs["status"] == "delivery_unknown"
    assert result["upload_status"] == "uploaded"
    assert post.call_args.kwargs["json"]["receive_id"] == "chat"
    expected = (
        "delivery_unknown"
        if isinstance(response, Exception) or response.get("data") == {}
        else "failed"
        if response["code"]
        else "delivered"
    )
    assert result["status"] == expected


def test_schema_and_original_message():
    args = {"op": "prepare", "snapshot_id": "s"}
    assert VALIDATOR.is_valid(args)
    for key in ("path", "owner", "chat", "channel", "report_id", "include_html"):
        assert not VALIDATOR.is_valid({**args, key: "bad"})
    token = "vr_" + "1" * 32
    text = "确认发送估值报告 " + token
    for raw in (text, "不要" + text, text + "。", "确认估值规则 " + token):
        for parent in ("", "other"):
            payload = protect_ingress(
                {
                    "_valuation_digest": "fake",
                    "event": {
                        "message": {
                            "content": json.dumps({"text": raw}),
                            "parent_id": parent,
                        }
                    },
                }
            )
            assert token not in str(payload)
            assert payload.get("_valuation_digest") == (
                digest(text) if raw == text and not parent else None
            )


def test_composition_needs_reconciliation():
    from src.valuation.report_view import composition_points

    parts = [{"label": "A", "value": 3}, {"label": "B", "value": -1}]
    composition = {
        "available": True,
        "scenario": "base",
        "currency": "CNY",
        "rate": 0.07,
        "parts": parts,
        "total": 2,
        "reported_total": 2,
        "reconciled": True,
        "difference": 0,
        "tolerance": 0,
    }
    valuation = {"hurdle_prices": {"0.07": 2}}
    assert composition_points(composition, valuation, "CNY")[-1] == ["分项合计", 2]
    assert composition_points(composition, valuation, "HKD") == []
    assert (
        composition_points({**composition, "reconciled": False}, valuation, "CNY") == []
    )
    assert composition_points(composition, {}, "CNY") == []
    parts[0]["value"] = 4
    assert composition_points(composition, valuation, "CNY") == []


def test_report_job_cancel_unauthorized_and_pinned(service, now, monkeypatch):
    api = service
    api.runtime.stop(timeout=4)
    job = prepare(api)
    assert job["state"] == "queued"
    with pytest.raises(Rejected, match="job_not_found"):
        api.status("other", "m", job["job_id"], "r", cancel=True)
    assert (
        api.status(SCOPE, "m", job["job_id"], "r", cancel=True)["state"] == "cancelled"
    )
    with api.store.connection() as db:
        db.execute("CREATE TABLE valuation_lines(rule TEXT)")
        db.execute("INSERT INTO valuation_lines VALUES(?)", (service.key,))
    monkeypatch.setattr("src.valuation.artifacts.utcnow", lambda: now + RETENTION)
    api.archive.cleanup()
    assert (api.jobs.runner.root / api.key / "bundle.json").exists()


def test_authorization_changed_before_send(service, archived):
    token = archived["confirmation_token"]
    service.activate("chat", "alice", "draft", token)
    service.allowed = lambda chat: False
    with pytest.raises(Rejected, match="denied"):
        service.confirm("chat", "alice", "confirm", sha(token.encode()), "r")
    service.transport.assert_not_called()


def test_no_preview_activation_on_failed_thumbnail(service, archived):
    from src.interactive.assistant.valuation_report_tools import show

    bot = Mock()
    bot.valuation.reports = service
    service.transport.return_value = {"status": "delivery_unknown"}
    response = {
        "state": "requires_confirmation",
        "data": {**archived, "thumbnail": {"name": "preview.png"}},
    }
    show(
        bot,
        {
            "sender": "alice",
            "chat": "chat",
            "message_id": "draft",
            "valuation_report_result": response,
        },
    )
    with pytest.raises(Rejected, match="denied"):
        service.confirm(
            "chat",
            "alice",
            "confirm",
            sha(archived["confirmation_token"].encode()),
            "r",
        )
    assert "未激活" in bot._reply.call_args.args[1]


def test_native_report_read_is_bounded_private_and_never_sends(service, monkeypatch):
    monkeypatch.setattr("src.valuation.reports.REPORT_PAGE_CHARS", 2)
    args = {"op": "read", "snapshot_id": service.key}
    first = service.query("chat", "alice", "read", args, "r")["data"]
    assert first["next_offset"] == 2
    assert len(first["markdown"]) == 2
    assert first["identity"]["symbol"] == "601318.SS"
    second = service.query("chat", "alice", "next", dict(args, offset=2), "r")["data"]
    assert second["offset"] == 2
    assert second["report_sha256"] == first["report_sha256"]
    with pytest.raises(Rejected, match="snapshot_invalid"):
        service.query("chat", "bob", "read", args, "r")
    for key in ("include_html", "confirmation_token", "report_id"):
        assert not VALIDATOR.is_valid({**args, key: True})
    assert not VALIDATOR.is_valid({"op": "prepare", "snapshot_id": service.key, "offset": 1})
    service.transport.assert_not_called()


def test_native_stock_preview_is_the_validated_markdown(service):
    response = prepare(service, original=True)
    assert response["state"] == "requires_confirmation"
    data = response["data"]
    assert [item["name"] for item in data["attachments"]] == ["report.md"]
    _, files, _ = service.archive.read(SCOPE, data["report_id"])
    assert files["report.md"] == (service.jobs.runner.root / service.key / "report.md").read_bytes()
    assert not VALIDATOR.is_valid(
        {"op": "prepare", "original": True, "include_html": True, "snapshot_id": service.key}
    )
    service.transport.assert_not_called()
