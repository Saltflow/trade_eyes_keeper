"""P1b registry contract, selector validation and real field-capability replay.

Mutated registry examples are synthetic validation failures. HK/SGX/SEC title
tests read the separately manifested official source material, not factories.
"""

import copy
import hashlib
import json
from collections import Counter
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from pypdf import PdfReader

from src.triggers.announcement_categories import (
    CATEGORY_IDS,
    MARKETS,
    REGISTRY_VERSION,
    load_registry,
    query_categories,
    query_document_subtypes,
    validate_selector,
)
from src.triggers.announcement_keywords import (
    compile_selection,
    content_hash,
    load_catalog,
    match_announcement,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests/fixtures/announcements/p1b"


def read_json(path):
    return json.loads(path.read_text("utf-8"))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def registry():
    return load_registry(REGISTRY_VERSION)


def literal(*words):
    return compile_selection(keywords=words, synonyms_version="literal-only")


def test_all_15_categories_and_75_cells_match_frozen_design(registry):
    contract = read_json(FIXTURES / "design_contract.json")
    data = registry.data
    assert registry.sha256 == content_hash(data)
    assert {c["id"] for c in data["categories"]} == CATEGORY_IDS
    assert len(data["categories"]) == 15
    assert len(data["matrix"]) == 75
    expected = {}
    for row in contract["matrix_rows"]:
        cid, *cells = [c.strip() for c in row.split("|")[1:-1]]
        for market, cell in zip(MARKETS, cells, strict=True):
            expected[(cid, market)] = (cell[0], cell[2:])
    assert {
        (c["category_id"], c["market"]): (c["status"], c["signal_contract"])
        for c in data["matrix"]
    } == expected
    assert Counter(c["status"] for c in data["matrix"]) == {"C": 58, "U": 15, "N": 2}
    assert all(c["runtime_validation"] == "unverified" for c in data["matrix"])
    for row, category in zip(
        contract["category_rows"], data["categories"], strict=True
    ):
        identity, labels, evidence, exclusions = [
            c.strip() for c in row.split("|")[1:-1]
        ]
        assert category["id"] == identity.split()[0]
        assert category["key"] == identity.split("`")[1]
        assert category["name"] == labels.split("；")[0]
        assert category["evidence_requirement"] == evidence
        assert category["must_not_infer"] == exclusions
        assert category["stage_support"]["default"] == "unknown"


def test_registry_reference_hashes_and_V_requires_fixture_design_proof(registry):
    data = registry.data
    evidence = {e["id"]: e for e in data["evidence"]}
    for item in evidence.values():
        assert sha(ROOT / item["path"]) == item["sha256"]
    for cell in data["matrix"]:
        assert all(ref in evidence for ref in cell["evidence_refs"])
        if cell["status"] in {"C", "U"}:
            assert cell["gap"] and cell["acceptance_conditions"]
        if cell["status"] == "N":
            assert cell["unsupported_reason"]
        if cell["status"] == "V":
            assert cell["runtime_validation"] == "verified"
            proofs = [
                evidence[r]
                for r in cell["evidence_refs"]
                if evidence[r]["kind"] == "classification_replay"
            ]
            assert proofs
            for proof in proofs:
                assert proof["fixture_refs"] and proof["design_refs"]
                assert (
                    proof["positive_ids"] and proof["negative_ids"] and proof["passed"]
                )


@pytest.mark.parametrize(
    "mutation,error",
    [
        ("bad_hash", "hash_mismatch"),
        ("duplicate_id", "duplicate_category_id"),
        ("unknown_id", "unknown_category_id"),
        ("missing_category", "incomplete_categories"),
        ("duplicate_key", "duplicate_category_key"),
        ("duplicate_cell", "invalid_matrix_keys"),
        ("missing_cell", "incomplete_support_matrix"),
        ("bad_state", "unknown_support_status"),
        ("missing_gap", "missing_evidence_gap"),
        ("missing_conditions", "missing_acceptance_conditions"),
        ("missing_reference", "missing_evidence_reference"),
        ("bad_relationship", "invalid_relationship_reference"),
        ("bad_subtype_category", "unknown_subtype_category"),
        ("duplicate_subtype", "duplicate_subtype_id"),
        ("unknown_stage", "invalid_stage_contract"),
        ("empty_levels", "unknown_evidence_level"),
        ("path_traversal", "invalid_evidence_path"),
        ("unearned_V", "V_without_runtime_verification"),
        ("unearned_V_with_verified_flag", "V_without_classification_replay"),
    ],
)
def test_loader_rejects_invalid_registry_even_with_recomputed_hash(
    tmp_path, registry, mutation, error
):
    data = copy.deepcopy(registry.data)
    if mutation == "bad_hash":
        data["categories"][0]["name"] = "tampered"
    elif mutation == "duplicate_id":
        data["categories"][1]["id"] = "C01"
    elif mutation == "unknown_id":
        data["categories"][1]["id"] = "C99"
    elif mutation == "missing_category":
        data["categories"].pop()
    elif mutation == "duplicate_key":
        data["categories"][1]["key"] = data["categories"][0]["key"]
    elif mutation == "duplicate_cell":
        data["matrix"][1] = copy.deepcopy(data["matrix"][0])
    elif mutation == "missing_cell":
        data["matrix"].pop()
    elif mutation == "bad_state":
        data["matrix"][0]["status"] = "supported"
    elif mutation == "missing_gap":
        data["matrix"][0]["gap"] = ""
    elif mutation == "missing_conditions":
        data["matrix"][0]["acceptance_conditions"] = []
    elif mutation == "missing_reference":
        data["matrix"][0]["evidence_refs"] = ["missing"]
    elif mutation == "bad_relationship":
        data["relationships"][0]["target"] = "C99"
    elif mutation == "bad_subtype_category":
        data["document_subtypes"][0]["conditional_categories"] = ["C99"]
    elif mutation == "duplicate_subtype":
        data["document_subtypes"].append(copy.deepcopy(data["document_subtypes"][0]))
    elif mutation == "unknown_stage":
        data["categories"][0]["stage_support"]["values"].append("invented")
    elif mutation == "empty_levels":
        data["categories"][0]["evidence_levels"] = []
    elif mutation == "path_traversal":
        data["evidence"][0]["path"] = "../outside"
    else:
        data["matrix"][0]["status"] = "V"
        if mutation.endswith("with_verified_flag"):
            data["matrix"][0]["runtime_validation"] = "verified"
    if mutation != "bad_hash":
        data["sha256"] = content_hash(data)
    path = tmp_path / "invalid_registry.json"
    path.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    with pytest.raises(ValueError, match=error):
        load_registry(REGISTRY_VERSION, path)


def test_loader_version_hash_lock_and_duplicate_json_keys(tmp_path, registry):
    with pytest.raises(ValueError, match="version_mismatch"):
        load_registry("unpublished")
    with pytest.raises(ValueError, match="stored_registry_hash"):
        load_registry(REGISTRY_VERSION, expected_hash="bad")
    assert (
        load_registry(REGISTRY_VERSION, expected_hash=registry.sha256).sha256
        == registry.sha256
    )
    path = tmp_path / "duplicate.json"
    path.write_text('{"version":"a","version":"b"}', "utf-8")
    with pytest.raises(ValueError, match="duplicate_json_key"):
        load_registry(REGISTRY_VERSION, path)


def test_query_returns_per_market_gaps_and_copy_isolation(registry):
    preview = query_categories(registry, ["C03", "distribution", "C14"])
    assert [c["id"] for c in preview["selected_categories"]] == ["C03", "C14"]
    assert len(preview["support"]) == 10
    assert all(not c["ready_for_classification"] for c in preview["support"])
    preview["selected_categories"][0]["name"] = "mutated preview"
    assert (
        query_categories(registry, ["C03"])["selected_categories"][0]["name"]
        != "mutated preview"
    )
    for bad in ([], ["C99"], ["hk.next_day_return"], "C01"):
        with pytest.raises(ValueError):
            query_categories(registry, bad)


def test_security_type_is_explicit_not_inferred_from_symbol(registry):
    missing = query_categories(registry, ["C14"], market="SGX", symbol="C38U.SI")
    assert missing["support"][0]["status"] == "U"
    assert "security_type_evidence_required" in missing["support"][0]["diagnostics"]
    fund = query_categories(
        registry, ["C14"], market="SGX", symbol="C38U.SI", security_type="REIT"
    )
    assert fund["support"][0]["status"] == "C"
    company = query_categories(
        registry, ["C14"], market="SGX", symbol="company", security_type="company"
    )
    assert company["support"][0]["status"] == "N"
    assert company["support"][0]["design_status"] == "C"
    with pytest.raises(ValueError, match="verified_security_type"):
        query_categories(registry, ["C14"], market="A", symbol="508091")
    with pytest.raises(ValueError, match="market_security_type_conflict"):
        query_categories(registry, ["C03"], market="A_company", security_type="fund")


def test_distribution_relationship_is_conditional_single_document_not_classifier(
    registry,
):
    preview = query_categories(registry, ["C14"], market="A_fund")
    relation = preview["relationships"][0]
    assert relation["source"] == "C14" and relation["target"] == "C03"
    assert relation["condition"] == "fund_distribution"
    assert relation["same_document_event"] is True
    assert relation["automatic_for_all_c14"] is False
    assert "premium_risk" in relation["not_for"]
    assert [c["id"] for c in preview["selected_categories"]] == ["C14"]


def test_ah_sec_and_routine_boundaries_are_metadata_only(registry):
    data = registry.data
    boundary = data["boundaries"]
    ah = boundary["ah_overseas"]
    assert (
        ah["requires_official_relationship"]
        and ah["unknown_action"] == "retain_with_diagnostic"
    )
    assert ah["explicit_override_allowed"] and not ah["infer_relationship_from_symbol"]
    assert ah["a_side_missing_monitoring_gap_required"]
    assert boundary["hk_repurchase"]["include_routine_does_not_change_category"]
    hk = query_document_subtypes(registry, ["hk.next_day_return"], market="HK")
    assert hk["document_subtypes"][0]["conditional_categories"] == []
    us = query_document_subtypes(
        registry, ["us.nport", "us.13f", "us.144"], market="US"
    )
    assert us["document_subtypes"][0]["conditional_categories"] == []
    assert us["document_subtypes"][2]["stage_if_evidenced"] == "proposal"
    assert us["document_subtypes"][2]["conditional_categories"] == ["C05"]
    assert not boundary["sec"]["routine_default_excludes_3_4_5_13DG"]
    assert boundary["sec"]["1.01_not_sufficient_for"] == ["C07"]
    assert boundary["sec"]["2.02_not_sufficient_for"] == ["C02"]
    assert boundary["sec"]["5.02_not_sufficient_for"] == ["C10", "C11"]
    assert boundary["sec"]["missing_items_preserve_valid_8k"]
    assert boundary["sec"]["unknown_form_not_8k_fallback"]
    assert boundary["sgx_general"]["fallback_category"] == "C15"
    assert boundary["sgx_general"]["evidence_level"] == "source_broad"
    assert not boundary["sgx_general"]["economic_materiality_verified"]
    assert not boundary["sgx_general"]["exclude_whole_category"]


@pytest.mark.parametrize(
    "args,valid,operator",
    [
        (
            {
                "selection": "keyword",
                "keywords": ["资产注入"],
                "market": "A",
                "symbol": "000958",
            },
            True,
            None,
        ),
        ({"selection": "keyword", "keywords": ["x"], "market": "US"}, True, None),
        ({"selection": "category", "categories": ["C01"], "market": "HK"}, True, None),
        ({"selection": "category", "categories": ["C07"], "market": "US"}, True, None),
        ({"selection": "both", "keywords": ["x"], "categories": ["C01"]}, True, "OR"),
        (
            {
                "selection": "both",
                "keywords": ["x"],
                "categories": ["C01"],
                "operator": "AND",
            },
            True,
            "AND",
        ),
        (
            {
                "selection": "both",
                "keywords": ["x"],
                "categories": ["C01"],
                "operator": "",
            },
            False,
            "",
        ),
        ({"selection": "keyword"}, False, None),
        ({"selection": "category"}, False, None),
        ({"selection": "both", "keywords": ["x"]}, False, "OR"),
        ({"selection": "both", "categories": ["C01"]}, False, "OR"),
        ({"selection": "category", "categories": ["C99"]}, False, None),
        (
            {"selection": "keyword", "keywords": ["x"], "categories": ["C01"]},
            False,
            None,
        ),
        (
            {"selection": "category", "categories": ["C01"], "keywords": ["x"]},
            False,
            None,
        ),
        (
            {"selection": "category", "categories": ["C14"], "market": "A_company"},
            False,
            None,
        ),
        ({"selection": "keyword", "keywords": ["x"], "operator": "OR"}, False, None),
        (
            {
                "selection": "subtypes",
                "document_subtypes": ["us.nport"],
                "market": "US",
                "include_routine": True,
            },
            True,
            None,
        ),
        (
            {
                "selection": "subtypes",
                "document_subtypes": ["us.nport"],
                "market": "US",
            },
            False,
            None,
        ),
        (
            {
                "selection": "subtypes",
                "document_subtypes": ["us.nport"],
                "market": "HK",
                "include_routine": True,
            },
            False,
            None,
        ),
        (
            {
                "selection": "subtypes",
                "document_subtypes": ["C01"],
                "include_routine": True,
            },
            False,
            None,
        ),
        ({"selection": "category", "categories": "C01"}, False, None),
        ({"selection": "unknown"}, False, None),
    ],
)
def test_selector_branch_truth_validation(registry, args, valid, operator):
    result = validate_selector(registry, **args)
    assert result.valid is valid
    assert result.operator == operator
    if not valid:
        assert result.diagnostics
    if valid and args["selection"] in {"category", "both"}:
        assert any(d.startswith("category_support:") for d in result.diagnostics)
        assert all(
            not c["ready_for_classification"]
            for c in result.category_preview["support"]
        )
    if valid and args["selection"] == "keyword":
        assert result.category_preview is None


def test_keyword_preview_reuses_pinned_p1a_catalog_without_mutation(registry):
    catalog = load_catalog("asset-topics-2026-12-10-v2")
    preview = validate_selector(
        registry,
        selection="keyword",
        topics=["asset_injection"],
        synonyms_version=catalog.version,
        alias_catalog=catalog,
    )
    assert preview.valid and preview.category_preview is None
    assert preview.keywords.synonyms_version == catalog.version
    assert any(term.phrase == "发行股份购买资产" for term in preview.keywords.terms)


def test_fixture_manifests_and_derived_sgx_rows_are_source_faithful():
    manifest = read_json(FIXTURES / "manifest.json")
    for entry in manifest["files"]:
        path = FIXTURES / entry["file"]
        assert sha(path) == entry["sha256"]
        assert path.stat().st_size == entry["size_bytes"]
        assert entry["synthetic"] is False
        assert all(
            k in entry for k in ("url", "fetched_at", "scope", "http_status", "purpose")
        )
        if entry["capture_kind"] == "original_http_response":
            assert entry["http_status"] == 200
            assert entry["url"].startswith("https://")
        if entry["id"].startswith("SGX-"):
            subset = read_json(path)
            original = ROOT / subset["source_file"]
            assert sha(original) == subset["source_sha256"] == entry["source_sha256"]
            rows = read_json(original)["data"]
            assert subset["data"] == [rows[i] for i in subset["row_indices_0_based"]]


def test_real_hk_traditional_and_english_titles_with_original_spans():
    rows = read_json(FIXTURES / "hkex_title_rows.json")["data"]
    for row in rows:
        source = ROOT / row["source_file"]
        assert sha(source) == row["source_sha256"]
        if row["language"] == "en":
            lines = PdfReader(source).pages[0].extract_text().splitlines()
            start, end = row["location"]["lines_1_based"]
            assert row["title_raw_lines"] == lines[start - 1 : end]
            assert row["title"] == " ".join(row["title_raw_lines"])
            phrase = "announcement of the results"
        else:
            soup = BeautifulSoup(source.read_text("utf-8"), "html.parser")
            i = int(row["location"].split("[")[1][:-1])
            assert (
                soup.select(".doc-link a")[i].get_text(" ", strip=True) == row["title"]
            )
            phrase = (
                "股份购回"
                if "購回" in row["title"]
                else "业绩公布"
                if "業績" in row["title"]
                else "刊发定价补充文件"
            )
        result = match_announcement(literal(phrase), market="HK", title=row["title"])
        assert result.matched and result.field_available
        assert all(
            row["title"][e.raw_start : e.raw_end] == e.raw_fragment
            for e in result.evidence
        )
    assert not match_announcement(
        literal("业绩公布"), market="HK", title=rows[-1]["title"]
    ).matched
    assert not match_announcement(literal("x"), market="HK", title=None).field_available


def test_real_sgx_general_repl_wd_title_boundaries():
    general_rows = read_json(FIXTURES / "sgx_C38U_page0_title_rows.json")["data"]
    row = general_rows[0]
    result = match_announcement(
        literal("business updates"),
        market="SGX",
        title=row["title"],
        category=row["category_name"],
    )
    assert result.matched and result.selected_text == "3Q 2026 Business Updates"
    assert not match_announcement(
        literal("General Announcement"),
        market="SGX",
        title=row["title"],
        category=row["category_name"],
    ).matched
    lifecycle_rows = read_json(FIXTURES / "sgx_XND_page0_title_rows.json")["data"]
    assert {r["title"].split("::")[0] for r in lifecycle_rows} == {"REPL", "WD"}
    for row in lifecycle_rows:
        result = match_announcement(
            literal("Appointment of Director"),
            market="SGX",
            title=row["title"],
            category=row["category_name"],
        )
        assert result.matched
        # P1a intentionally retains unknown multi-prefix structures in full.
        assert result.selected_text == result.raw_text == row["title"]
        assert (
            "sgx_unknown_prefix_structure:original_title_retained" in result.diagnostics
        )
        assert result.raw_text.startswith(("REPL::", "WD::"))
        assert all(
            result.raw_text[e.raw_start : e.raw_end] == e.raw_fragment
            for e in result.evidence
        )


def test_real_sec_submissions_columns_and_keyword_field_boundaries():
    payload = read_json(FIXTURES / "sec_AAPL_submissions.json")
    assert str(payload["cik"]).zfill(10) == "0000320193"
    assert "AAPL" in payload["tickers"]
    rows = payload["filings"]["recent"]
    count = len(rows["accessionNumber"])
    for key in (
        "form",
        "primaryDocDescription",
        "items",
        "acceptanceDateTime",
        "filingDate",
    ):
        assert len(rows[key]) == count
    assert any(value for value in rows["items"])
    assert all(value for value in rows["acceptanceDateTime"])
    index = next(
        i for i, value in enumerate(rows["primaryDocDescription"]) if value == "8-K"
    )
    form = rows["form"][index]
    result = match_announcement(literal("8-K"), market="US", title=form)
    assert not result.field_available and not result.matched
    result = match_announcement(
        literal("8-K"),
        market="US",
        form=form,
        primary_doc_description=rows["primaryDocDescription"][index],
        field="primaryDocDescription",
    )
    assert not result.field_available and not result.matched
    # Locally generated Chinese text is explicitly synthetic, not SEC raw data.
    assert not match_announcement(
        literal("重大事项报告"), market="US", title=f"{form} · 重大事项报告"
    ).matched
    index = next(
        i
        for i, value in enumerate(rows["primaryDocDescription"])
        if value == "DEFINITIVE PROXY STATEMENT"
    )
    description = rows["primaryDocDescription"][index]
    result = match_announcement(
        literal("proxy statement"),
        market="US",
        form=rows["form"][index],
        primary_doc_description=description,
        field="primaryDocDescription",
    )
    assert result.field_available and result.matched
    assert result.evidence[0].field == "primaryDocDescription"
    assert result.evidence[0].raw_fragment == "PROXY STATEMENT"
    # A genuine document description is not proof of arbitrary business topics.
    assert not match_announcement(
        literal("资产注入"),
        market="US",
        form=rows["form"][index],
        primary_doc_description=description,
        field="primaryDocDescription",
    ).matched


def test_registry_and_selector_queries_do_not_access_network_or_db(
    monkeypatch, registry
):
    import sqlite3

    import requests

    def forbidden(*args, **kwargs):
        pytest.fail("P1b must remain offline metadata/selector functions")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    assert query_categories(registry, ["C01"], market="HK")["support"]
    assert validate_selector(registry, selection="keyword", keywords=["业绩"]).valid
