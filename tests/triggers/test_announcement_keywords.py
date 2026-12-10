"""P1a: real CNINFO/SGX evidence; synthetic strings explicitly marked below.

No provider, trigger runtime, channel, or external HTTP is called by these tests.
"""

import copy
import hashlib
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from pypdf import PdfReader

from src.triggers.announcement_keywords import (
    DATA_DIR,
    NORMALIZATION_VERSION,
    compile_selection,
    content_hash,
    load_catalog,
    match_announcement,
    normalize_text,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests/fixtures/announcements/000958"
CANDIDATE_VERSION = "asset-topics-2026-12-10-v1"
APPROVED_VERSION = "asset-topics-2026-12-10-v2"
TARGET_ALIAS = "asset_injection.share_purchase"


@pytest.fixture(scope="module")
def real_rows():
    data = json.loads((FIXTURES / "metadata.json").read_text("utf-8"))
    assert data["synthetic"] is False
    return {row["purpose"]: row for row in data["announcements"]}


@pytest.fixture
def synthetic_approved_catalog(tmp_path):
    """Exercise approval behavior before publishing actual approved data.

    This temporary catalog is test-only, not an assertion of production approval.
    Real P/N/B evidence is used as matching input, never fabricated titles.
    """
    payload = json.loads((DATA_DIR / "aliases.json").read_text("utf-8"))
    version = copy.deepcopy(payload["versions"][0])
    for alias in version["aliases"]:
        if alias["alias_id"] == TARGET_ALIAS:
            alias["status"] = "approved"
            alias["approval"] = {"synthetic": True, "purpose": "exercise approved path"}
        alias["sha256"] = content_hash(alias)
    version["sha256"] = content_hash(version)
    path = tmp_path / "synthetic_catalog.json"
    path.write_text(json.dumps({"versions": [version]}, ensure_ascii=False), "utf-8")
    return load_catalog(CANDIDATE_VERSION, path)


def literal(*keywords):
    return compile_selection(keywords=keywords, synonyms_version="literal-only")


def topic(catalog):
    return compile_selection(
        topics=["asset_injection"], synonyms_version=catalog.version, catalog=catalog
    )


def test_real_fixture_hashes_and_pdf_metadata_exactly_reproducible(real_rows):
    manifest = json.loads((FIXTURES / "manifest.json").read_text("utf-8"))
    assert manifest["synthetic"] is False
    assert {e["purpose"] for e in manifest["files"]} == {"P", "N", "B"}
    for entry in [*manifest["files"], manifest["metadata"]]:
        raw = (FIXTURES / entry["file"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == entry["sha256"]
        assert len(raw) == entry["size_bytes"]
    for role, row in real_rows.items():
        entry = next(x for x in manifest["files"] if x["purpose"] == role)
        assert entry["source_url"] == row["source_url"]
        assert row["published_at"] is None and row["time_precision"] == "date"
        text = PdfReader(FIXTURES / entry["file"]).pages[0].extract_text()
        start, end = row["evidence_location"]["text_lines_1_based"]
        lines = text.splitlines()[start - 1 : end]
        assert lines == row["title_raw_lines"]
        assert "".join(lines) == row["title"]
        assert row["bulletin_number"] in text and "000958" in text
        assert row["fetched_at"] == entry["fetched_at"]


def test_real_p_does_not_match_literal_asset_injection(real_rows):
    result = match_announcement(
        literal("资产注入"), market="A", title=real_rows["P"]["title"]
    )
    assert result.field_available and not result.matched
    assert result.evidence == ()


@pytest.mark.parametrize("role,expected", [("P", True), ("N", False), ("B", True)])
def test_real_pnb_with_approved_path(
    real_rows, synthetic_approved_catalog, role, expected
):
    result = match_announcement(
        topic(synthetic_approved_catalog), market="A", title=real_rows[role]["title"]
    )
    assert result.matched is expected
    if expected:
        assert result.matched_alias_ids == (TARGET_ALIAS,)
        assert result.matched_keywords == ("资产注入",)
        assert result.alias_locks == topic(synthetic_approved_catalog).alias_locks
        assert result.normalization_version == NORMALIZATION_VERSION
        for evidence in result.evidence:
            assert evidence.field == "title"
            assert (
                evidence.raw_fragment
                == result.raw_text[evidence.raw_start : evidence.raw_end]
            )
            assert evidence.raw_fragment == "发行股份购买资产"
            assert evidence.alias_hash
    if role == "B":
        hint = next(h for h in result.stage_hints if h.code == "unlock_follow_up")
        assert hint.label == "解禁后续/后续进展"
        assert hint.raw_fragment == "解除限售"
        assert result.raw_text[hint.raw_start : hint.raw_end] == hint.raw_fragment
    if role == "P":
        assert "issuance_results" in {h.code for h in result.stage_hints}


def test_candidate_baseline_stays_disabled_and_diagnostic(real_rows):
    selection = topic(load_catalog(CANDIDATE_VERSION))
    assert selection.alias_locks == ()
    result = match_announcement(selection, market="A", title=real_rows["P"]["title"])
    assert not result.matched
    assert (
        f"alias_not_enabled:{TARGET_ALIAS}:candidate:recall_gap" in result.diagnostics
    )


@pytest.mark.parametrize(
    "phrase",
    [
        "注入资产",
        "发行股份及支付现金购买资产",
        "资产重组",
        "重大资产重组",
        "购买资产",
        "资产置换",
    ],
)
def test_other_candidates_never_expand(synthetic_approved_catalog, phrase):
    # Synthetic title isolates a candidate; it is not a real issuer disclosure.
    result = match_announcement(
        topic(synthetic_approved_catalog), market="A", title=phrase
    )
    assert not result.matched
    assert any("alias_not_enabled:" in d for d in result.diagnostics)


@pytest.mark.parametrize(
    "raw,phrase,expected",
    [
        ("發行股份購買資產", "发行股份购买资产", True),
        ("發 行股份\n購買資產", "发行股份购买资产", True),
        ("資產\u3000注入", "资产注入", True),
        ("ＢＵＳＩＮＥＳＳ\tＵｐｄａｔｅｓ", "business updates", True),
        ("Business，Updates", "business updates", True),
        ("资产，注入", "资产注入", False),
        ("资产、注入", "资产注入", False),
        ("business,updates", "businessupdates", False),
        ("Ａ（Ｂ）", "a(b)", True),
        ("Straße", "STRASSE", True),
        ("Cafe\u0301", "CAFÉ", True),
        ("\ufb03", "ffi", True),
        ("\u1100\u1161", "가", True),
    ],
)
def test_synthetic_normalization_and_original_offsets(raw, phrase, expected):
    result = match_announcement(literal(phrase), market="HK", title=raw)
    assert result.matched is expected
    for evidence in result.evidence:
        assert evidence.raw_fragment == raw[evidence.raw_start : evidence.raw_end]
        assert normalize_text(evidence.raw_fragment).text == normalize_text(phrase).text


@pytest.mark.parametrize(
    "prefix", ["不", "未", "无", "終止", "取消", "更正", "解除限售"]
)
def test_synthetic_negation_lifecycle_words_preserved(prefix):
    raw = prefix + "發行股份購買資產"
    normalized = normalize_text(raw)
    assert normalized.text.startswith(normalize_text(prefix).text)
    result = match_announcement(literal("发行股份购买资产"), market="A", title=raw)
    assert result.matched  # negative progress is not silently excluded
    assert result.raw_text == raw


@pytest.mark.parametrize("title", ["不构成资产重组", "终止资产重组"])
def test_synthetic_broad_reorganization_not_asset_injection(
    synthetic_approved_catalog, title
):
    assert not match_announcement(
        topic(synthetic_approved_catalog), market="A", title=title
    ).matched


def test_real_sgx_business_updates_preserves_original_offsets():
    payload = json.loads(
        (ROOT / "tests/fixtures/report_fixes/sgx/C38U_page0.json").read_text("utf-8")
    )
    row = next(
        r
        for r in payload["data"]
        if r["title"] == "General Announcement::3Q 2026 Business Updates"
    )
    result = match_announcement(
        literal("business updates"),
        market="SGX",
        title=row["title"],
        category=row["category_name"],
    )
    assert result.matched and result.selected_text == "3Q 2026 Business Updates"
    assert result.raw_text == row["title"]
    hit = result.evidence[0]
    assert row["title"][hit.raw_start : hit.raw_end] == "Business Updates"
    assert not match_announcement(
        literal("General Announcement"),
        market="SGX",
        title=row["title"],
        category=row["category_name"],
    ).matched


@pytest.mark.parametrize(
    "title,category",
    [
        ("Mystery::Business Updates", "General Announcement"),
        ("General Announcement::Business Updates", None),
        ("General Announcement::REPL::Business Updates", "General Announcement"),
        ("General Announcement::", "General Announcement"),
    ],
)
def test_synthetic_unknown_sgx_structure_kept(title, category):
    result = match_announcement(
        literal("Business Updates"), market="SGX", title=title, category=category
    )
    assert result.selected_text == title
    assert "sgx_unknown_prefix_structure:original_title_retained" in result.diagnostics


def test_synthetic_sgx_repl_wd_not_discarded():
    title = "General Announcement::REPL WD Business Updates"
    result = match_announcement(
        literal("business updates"),
        market="SGX",
        title=title,
        category="General Announcement",
    )
    assert result.selected_text.startswith("REPL WD")


def test_synthetic_us_requires_explicit_description_field():
    selection = literal("资产注入", "acquisition")
    unavailable = match_announcement(selection, market="US", title="8-K · 资产注入")
    assert not unavailable.matched and not unavailable.field_available
    not_selected = match_announcement(
        selection,
        market="US",
        title="8-K",
        primary_doc_description="Acquisition of assets",
    )
    assert not not_selected.field_available
    available = match_announcement(
        selection,
        market="US",
        field="primaryDocDescription",
        form="8-K",
        primary_doc_description="Acquisition of assets",
        title="8-K",
    )
    assert available.matched
    assert available.evidence[0].field == "primaryDocDescription"
    assert available.raw_text == "Acquisition of assets"


@pytest.mark.parametrize(
    "description",
    [
        "8-K",
        "Form 8-K",
        "8-K · Current Report",
        "重大事项报告",
        "8-K · 重大事项报告",
        "10-Q",
        "Annual Report",
    ],
)
def test_synthetic_us_generic_descriptions_unavailable(description):
    result = match_announcement(
        literal(description),
        market="US",
        field="primaryDocDescription",
        primary_doc_description=description,
    )
    assert not result.field_available and not result.matched


def test_multiple_keywords_topics_or_and_unknown_topic(synthetic_approved_catalog):
    selection = compile_selection(
        keywords=["分红"],
        topics=["asset_injection", "自定义未知主题"],
        catalog=synthetic_approved_catalog,
        synonyms_version=CANDIDATE_VERSION,
    )
    for raw in ["分红", "发行股份购买资产", "自定义未知主题"]:
        assert match_announcement(selection, market="A", title=raw).matched
    assert any("unknown_topic_no_expansion:" in d for d in selection.diagnostics)
    assert not match_announcement(selection, market="A", title="并购").matched


def test_scope_and_hash_locks(synthetic_approved_catalog, real_rows):
    catalog = synthetic_approved_catalog
    selection = topic(catalog)
    reloaded = compile_selection(
        topics=["asset_injection"],
        catalog=catalog,
        synonyms_version=catalog.version,
        expected_catalog_hash=selection.catalog_hash,
        expected_alias_locks=selection.alias_locks,
    )
    assert reloaded == selection
    with pytest.raises(ValueError, match="version_mismatch"):
        compile_selection(
            topics=["asset_injection"], catalog=catalog, synonyms_version="new"
        )
    with pytest.raises(ValueError, match="catalog_hash"):
        compile_selection(
            topics=["asset_injection"],
            catalog=catalog,
            synonyms_version=catalog.version,
            expected_catalog_hash="bad",
        )
    with pytest.raises(ValueError, match="alias_locks"):
        compile_selection(
            topics=["asset_injection"],
            catalog=catalog,
            synonyms_version=catalog.version,
            expected_alias_locks=[],
        )
    with pytest.raises(ValueError, match="normalization_version"):
        match_announcement(
            replace(selection, normalization_version="future"),
            market="A",
            title="资产注入",
        )
    hk = match_announcement(selection, market="HK", title=real_rows["P"]["title"])
    assert not hk.matched and any("alias_not_applicable" in d for d in hk.diagnostics)


def test_hash_tampering_rejected(tmp_path):
    data = json.loads((DATA_DIR / "aliases.json").read_text("utf-8"))
    data["versions"][0]["aliases"][0]["status"] = "approved"
    path = tmp_path / "tampered.json"
    path.write_text(json.dumps(data), "utf-8")
    with pytest.raises(ValueError, match="catalog_hash"):
        load_catalog(CANDIDATE_VERSION, path)
    data["versions"][0]["sha256"] = content_hash(data["versions"][0])
    path.write_text(json.dumps(data), "utf-8")
    with pytest.raises(ValueError, match="alias_hash"):
        load_catalog(CANDIDATE_VERSION, path)


@pytest.mark.parametrize(
    "phrase",
    ["", " ", "，", ".*", "资?产", "[资产]", "資＊產", "a|b", re.compile("资产")],
)
def test_invalid_or_pattern_input_rejected(phrase):
    with pytest.raises((ValueError, TypeError)):
        literal(phrase)


def test_missing_field_unknown_market_empty_selection_and_lists():
    result = match_announcement(literal("test"), market="A")
    assert not result.field_available and not result.matched
    with pytest.raises(ValueError, match="unsupported_market"):
        match_announcement(literal("test"), market="UNKNOWN", title="test")
    with pytest.raises(ValueError, match="at_least_one"):
        compile_selection(synonyms_version="literal-only")
    with pytest.raises(TypeError, match="phrase_lists"):
        compile_selection(keywords="test", synonyms_version="literal-only")


def test_ambiguity_is_observable_and_offsets_valid():
    mapping = (DATA_DIR / "TSCharacters.txt").read_text("utf-8")
    line = next(
        line
        for line in mapping.splitlines()
        if " " in line and not line.startswith("#")
    )
    source, choices = line.split("\t")
    result = normalize_text(source)
    assert result.text == choices.split()[0]
    assert any("traditional_ambiguity" in d for d in result.diagnostics)
    assert result.spans == ((0, 1),)


@pytest.mark.parametrize("role,expected", [("P", True), ("N", False), ("B", True)])
def test_published_approved_version_replays_real_fixtures(real_rows, role, expected):
    catalog = load_catalog(APPROVED_VERSION)
    selection = topic(catalog)
    assert [a.alias_id for a in catalog.aliases if a.status == "approved"] == [
        TARGET_ALIAS
    ]
    result = match_announcement(selection, market="A", title=real_rows[role]["title"])
    assert result.matched is expected
    assert result.synonyms_version == APPROVED_VERSION
    if role == "B":
        assert any(h.code == "unlock_follow_up" for h in result.stage_hints)
        assert result.evidence and result.raw_text == real_rows[role]["title"]
    # Publishing v2 never expands already pinned v1 selectors.
    assert not match_announcement(
        topic(load_catalog(CANDIDATE_VERSION)),
        market="A",
        title=real_rows[role]["title"],
    ).matched


def test_published_audit_data_and_normalization_provenance():
    data = json.loads((DATA_DIR / "aliases.json").read_text("utf-8"))
    manifest_bytes = (FIXTURES / "manifest.json").read_bytes()
    for version in data["versions"]:
        assert version["sha256"] == content_hash(version)
        for alias in version["aliases"]:
            assert alias["sha256"] == content_hash(alias)
            if alias["status"] == "approved":
                approval = alias["approval"]
                assert approval["pre_promotion_result"].startswith("62 passed")
                assert approval["reviewer"].strip()
                assert "implementation" not in approval["reviewer"].casefold()
                assert approval["policy_authorization"].strip()
                assert approval["acceptance_result"].strip()
                accepted_at = datetime.fromisoformat(approval["accepted_at"])
                assert accepted_at.utcoffset() == timedelta(hours=8)
                assert (
                    approval["fixture_manifest_sha256"]
                    == hashlib.sha256(manifest_bytes).hexdigest()
                )
                assert alias["positive_ids"] == ["K-000958-P", "K-000958-B"]
                assert alias["negative_ids"] == ["K-000958-N"]
                for source in alias["evidence_sources"]:
                    pdf = FIXTURES / source["location"]["file"]
                    assert (
                        source["sha256"] == hashlib.sha256(pdf.read_bytes()).hexdigest()
                    )
    normalization = json.loads(
        (DATA_DIR / "normalization_manifest.json").read_text("utf-8")
    )
    for entry in normalization["files"]:
        raw = (DATA_DIR / entry["file"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == entry["sha256"]
        assert len(raw) == entry["size_bytes"]


def test_matching_cannot_make_http_requests(monkeypatch, real_rows):
    import requests

    def forbidden(*args, **kwargs):
        pytest.fail("Pure matching must not make HTTP requests")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    result = match_announcement(
        topic(load_catalog(APPROVED_VERSION)), market="A", title=real_rows["P"]["title"]
    )
    assert result.matched
