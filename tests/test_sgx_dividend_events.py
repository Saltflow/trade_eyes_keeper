"""Official SGX captures plus explicitly synthetic adversarial field mutations."""

import hashlib
import json
from copy import deepcopy
from datetime import date, datetime
from fractions import Fraction
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest
import requests

from src.data.dividend_events import (
    DIVIDEND_EX_UNPAID,
    DIVIDEND_PENDING,
    SGX_DIVIDEND_SOURCE,
    DailyDividendEventResolver,
    _sgx_component,
    _sgx_notice_proof,
    _SGXDividendError,
)
from src.data.sgx_disclosures import SGXDisclosureProvider

FIXTURES = Path(__file__).parent / "fixtures/report_fixes/sgx"
AS_OF = date(2026, 12, 3)
AUGUST_REFS = {"SG260812CAPDBBKH", "SG260812DVCAO8O4", "SG260812DVCA5MOU"}
APRIL_REFS = {"SG260420CAPDOO06", "SG260420DVCAD3P4", "SG260420DVCA1Z3C"}
CUMULATIVE_REFS = {"SG250805CAPDHSDG", "SG250805DVCAZ2HA", "SG250805DVCAVIMH"}
RATE = "declared dividend/ distribution rate (per share/ unit)"


def read(name):
    return json.loads((FIXTURES / name).read_text("utf-8"))


@pytest.fixture(autouse=True)
def no_live_network(monkeypatch):
    blocked = Mock(side_effect=AssertionError("real transport forbidden"))
    monkeypatch.setattr("requests.sessions.Session.request", blocked)
    yield
    blocked.assert_not_called()


class CapturedSource:
    """Replay provider-derived views; mutations below are synthetic test cases."""

    def __init__(self):
        self.details = {
            code: read(code + ".details.json")
            for code in ("C38U.SI", "G3B.SI", "XND.SI", "XUS.SI")
        }
        self.calls = []
        self.fail_ref = None
        self.fetch_failure = None

    def fetch(self, code, start, end):
        self.calls.append(("fetch", code, start, end))
        if self.fetch_failure:
            raise self.fetch_failure
        # Using only captured dividend rows isolates parsing from directory
        # selection; the full raw-directory path is tested separately below.
        return [
            deepcopy(d)
            for d in self.details[code]
            if start.isoformat() <= d["date"] <= end.isoformat()
        ]

    def detail(self, item):
        self.calls.append(("detail", item["url"]))
        ref = item["fields"].get("corporate action reference", [""])[0]
        if ref == self.fail_ref:
            raise OSError("synthetic offline detail")
        return deepcopy(item)


@pytest.fixture
def replay(tmp_path, monkeypatch):
    resolver = DailyDividendEventResolver(
        {
            "storage": {"authority_root": str(tmp_path / "authority")},
            "point_in_time_data": {"output_dir": str(tmp_path / "pit")},
        }
    )
    source = CapturedSource()
    source.website = RawWebsite()
    provider = SGXDisclosureProvider(resolver.config, http=source.website)
    source.hub, source._get = provider.hub, provider._get
    monkeypatch.setattr(resolver, "_sgx_provider", lambda before_read=None: source)
    return resolver, source


def schedule(resolver, codes=("G3B.SI",), as_of=AS_OF, **kwargs):
    return resolver.public_schedule(
        {}, pd.DataFrame({"stock_code": list(codes)}), as_of=as_of, **kwargs
    )


def test_distributions_reuse_session_only_within_one_poll(replay, monkeypatch):
    resolver, source = replay
    build = Mock(return_value=source)
    monkeypatch.setattr(resolver, "_sgx_provider", build)
    codes = ("G3B.SI", "C38U.SI", "XND.SI", "XUS.SI")
    for n in (1, 2):
        result = schedule(resolver, codes)
        assert build.call_count == n
        assert all(sgx_coverage(result, c)["status"] == "available" for c in codes)
    assert len([x for x in source.calls if x[0] == "fetch"]) == 2 * len(codes)


def sgx_coverage(result, code):
    return next(
        c
        for c in result["coverage"]
        if c["code"] == code and c["source"] == SGX_DIVIDEND_SOURCE
    )


def august(source):
    return [d for d in source.details["C38U.SI"] if d["date"] == "2026-08-12"]


def g3b(source):
    return next(d for d in source.details["G3B.SI"] if d["date"] == "2026-11-30")


def cumulative_text():
    manifest = read("c38u_20250815_cumulative_manifest.json")
    raw = (FIXTURES / manifest["file"]).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == manifest["sha256"]
    assert set(manifest["refs"]) == CUMULATIVE_REFS
    return raw.decode("utf-8")


def cumulative_details():
    """Constructed detail adapters, NOT captured 2025 official detail records.

    Text/rates/period and ref set are evidenced; per-ref role bindings, ex date
    and provider metadata here are test inputs. URLs are synthetic, never fetched.
    """
    result = []
    bindings = {
        "capital": ("SG250805CAPDHSDG", "0.0015"),
        "cash_mandatory": ("SG250805DVCAZ2HA", "0.0033"),
        "cash_choice": ("SG250805DVCAVIMH", "0.0649"),
    }
    for template in august(CapturedSource()):
        detail = deepcopy(template)
        ref, rate = bindings[_sgx_component(detail)["kind"]]
        detail.update(
            date="2025-08-15",
            published_at="2025-08-15T12:00:00+08:00",
            url="https://links.sgx.com/1.0.0/corporate-announcements/test-adapter/"
            + ref,
            source_record={},
            attachments=[],
        )
        detail["attachments"] = [
            {
                "name": "SYNTHETIC transport for captured cumulative text.pdf",
                "url": detail["url"] + "/text-adapter.pdf",
            }
        ]
        fields = detail["fields"]
        fields.update(
            {
                "corporate action reference": [ref],
                "financial year end": ["31/12/2025"],
                "dividend/ distribution period": ["01/01/2025 TO 13/08/2025"],
                "ex date": ["13/08/2025"],
                "record date": ["13/08/2025"],
                "pay date": ["18/09/2025"],
            }
        )
        for key in (RATE, "gross rate (per share)", "net rate (per share)"):
            if key in fields:
                fields[key] = ["SGD " + rate] * len(fields[key])
        result.append(detail)
    return result


def test_real_cumulative_text_proves_exact_total_components_and_period():
    proof = _sgx_notice_proof(
        cumulative_text(), [_sgx_component(d) for d in cumulative_details()]
    )
    assert proof["distribution_period"] == "2025-01-01/2025-08-13"
    assert proof["total_cents"] == "6.97"
    assert proof["total_per_share"] == 0.0697
    assert proof["currency"] == "SGD"
    assert proof["currency_basis"] == "official_attachment"
    assert {c["kind"]: c["cents"] for c in proof["components"]} == {
        "cash_choice": "6.49",
        "cash_mandatory": "0.33",
        "capital": "0.15",
    }
    assert Fraction(proof["total_exact_fraction"]) == Fraction(697, 10000)


@pytest.mark.parametrize(
    "old,new,reason",
    [
        (
            "actual Cumulative",
            "estimated Cumulative",
            "attachment_explicit_composition_missing",
        ),
        ("actual Cumulative", "actual", "attachment_explicit_composition_missing"),
        ("per unit", "per ten units", "attachment_explicit_composition_missing"),
        ("1 January 2025", "2 January 2025", "attachment_period_mismatch"),
        (
            "6.97 Singapore cents",
            "6.97000001 Singapore cents",
            "attachment_rate_mismatch",
        ),
        ("6.49 Singapore cents", "6.48 Singapore cents", "attachment_rate_mismatch"),
        ("6.97 Singapore cents", "6.97 US cents", "attachment_currency_ambiguous"),
        ("0.33 Singapore cents", "0.33 US cents", "attachment_currency_ambiguous"),
        (
            "6.97 Singapore cents",
            "6.97 dollars",
            "attachment_explicit_composition_missing",
        ),
        (
            "comprises the three",
            "may comprise the three",
            "attachment_explicit_composition_missing",
        ),
    ],
)
def test_cumulative_form_keeps_strict_evidence_requirements(old, new, reason):
    text = " ".join(cumulative_text().split())
    assert old in text
    with pytest.raises(_SGXDividendError) as caught:
        _sgx_notice_proof(
            text.replace(old, new), [_sgx_component(d) for d in cumulative_details()]
        )
    assert caught.value.reason == reason


def test_cumulative_bare_cents_require_unanimous_detail_currency():
    text = cumulative_text().replace("Singapore cents", "cents")
    members = [_sgx_component(d) for d in cumulative_details()]
    proof = _sgx_notice_proof(text, members)
    assert proof["currency_basis"] == "unanimous_directly_linked_official_detail_rates"
    assert proof["total_cents"] == "6.97"
    members[0]["currency"] = "USD"
    with pytest.raises(_SGXDividendError) as caught:
        _sgx_notice_proof(text, members)
    assert caught.value.reason == "attachment_currency_ambiguous"


@pytest.mark.parametrize(
    "as_of,amounts", [(date(2026, 9, 1), [0.0204]), (date(2026, 12, 4), [])]
)
@pytest.mark.parametrize("corrupt", [False, True])
def test_historical_cumulative_group_preserves_whole_symbol_availability(
    replay, monkeypatch, as_of, amounts, corrupt
):
    resolver, source = replay
    # Include the 2025 group at BOTH report dates; do not pass merely because
    # the default 420-day window would exclude it in December.
    resolver.config["announcements"] = {
        "dividend_days": (date(2026, 12, 4) - date(2025, 8, 1)).days
    }
    source.details["C38U.SI"].extend(cumulative_details())
    original = resolver._sgx_verify_notice
    verified = []

    def verify(provider, members, diagnostic, before_read=None):
        if {m["ref"] for m in members} == CUMULATIVE_REFS:
            verified.append(True)
            text = cumulative_text()
            if corrupt:
                text = text.replace("6.97 Singapore cents", "6.98 Singapore cents")
            # Only the absent 2025 PDF transport is adapted. Its real production
            # extracted text goes through the unchanged proof/aggregation path.
            proof = _sgx_notice_proof(text, members)
            return {"rule": "test_text_adapter", "proof": proof}
        return original(provider, members, diagnostic, before_read)

    monkeypatch.setattr(resolver, "_sgx_verify_notice", verify)
    result = schedule(resolver, ("C38U.SI",), as_of)
    assert verified == [True]
    coverage = sgx_coverage(result, "C38U.SI")
    if corrupt:
        assert coverage["status"] == "unavailable"
        assert coverage["reason"] == "attachment_rate_mismatch"
        assert result["events"] == resolver.pending_events(result) == []
    else:
        assert result["status"] == coverage["status"] == "available"
        assert coverage["complete"] is True
        assert [e["cash_per_share"] for e in resolver.pending_events(result)] == amounts
        historical = [
            e for e in result["events"] if set(e["component_refs"]) == CUMULATIVE_REFS
        ]
        assert len(historical) == 1
        assert historical[0]["cash_per_share"] == 0.0697


def assert_unavailable(resolver, reason, code="C38U.SI", field=None):
    result = schedule(resolver, (code,))
    assert result["events"] == []
    coverage = sgx_coverage(result, code)
    assert coverage["status"] == "unavailable"
    assert coverage["complete"] is False
    assert coverage["rows"] == 0
    assert coverage["reason"] == reason
    assert coverage["gaps"][0]["reason"] == reason
    if field:
        assert coverage["gaps"][0]["field"] == field
    assert result["status"] == "partial"


def test_g3b_real_single_component_and_metadata(replay):
    resolver, source = replay
    result = schedule(resolver)
    pending = resolver.pending_events(result)
    assert len(pending) == 1
    event = pending[0]
    assert (
        event["cash_per_share"],
        event["currency"],
        event["ex_date"],
        event["payment_date"],
        event["status"],
    ) == (0.1314, "SGD", "2027-01-04", "2027-01-15", DIVIDEND_PENDING)
    assert event["component_refs"] == ["SG261130DVCA91C9"]
    assert event["record_date"] == "2027-01-05"
    assert event["published_at"] == "2026-11-30T17:22:31+08:00"
    public = next(e for e in result["events"] if e["plan_id"] == event["plan_id"])
    assert event["components"] == public["components"]
    assert event["source_urls"] == public["source_urls"]
    assert event["security_identity"]["isin_code"] == "SG1X52941694"
    assert event["merge_evidence"] == {"rule": "single_official_action"}
    assert sgx_coverage(result, "G3B.SI")["component_count"] == 2
    assert source.website.calls == []  # Single actions never read attachments.


@pytest.mark.parametrize(
    "as_of,expected",
    [
        (date(2026, 8, 18), DIVIDEND_PENDING),
        (date(2026, 8, 19), DIVIDEND_EX_UNPAID),
        (date(2026, 9, 24), DIVIDEND_EX_UNPAID),
        (date(2026, 9, 25), None),
        (AS_OF, None),
    ],
)
def test_c38u_real_components_lifetime_and_complete_evidence(replay, as_of, expected):
    resolver, _ = replay
    result = schedule(resolver, ("C38U.SI",), as_of)
    public = [e for e in result["events"] if set(e["component_refs"]) == AUGUST_REFS]
    assert len(public) == 1
    event = public[0]
    assert event["cash_per_share"] == 0.0204
    assert event["currency"] == "SGD"
    assert event["distribution_period"] == "2026-04-29/2026-06-30"
    assert sorted(c["cash_per_share"] for c in event["components"]) == [
        0.0005,
        0.0019,
        0.018,
    ]
    assert len(set(event["source_urls"])) == 3
    assert {c["ref"] for c in event["components"]} == AUGUST_REFS
    assert all(
        c["source_url"].startswith("https://links.sgx.com/")
        for c in event["components"]
    )
    assert all(c["published_at"].startswith("2026-08-12T") for c in event["components"])
    assert event["merge_evidence"]["rule"] == "same_period_complementary_tax_components"
    assert event["merge_evidence"]["pdf_content_verified_at_runtime"] is True
    proof = event["merge_evidence"]["proof"]
    assert proof["total_cents"] == "2.04"
    assert proof["currency_basis"] == "unanimous_directly_linked_official_detail_rates"
    assert proof["total_per_share"] == 0.0204
    assert {c["ref"] for c in proof["components"]} == AUGUST_REFS
    attachments = event["merge_evidence"]["attachments"]
    assert len(attachments) == 3
    assert len({a["url"] for a in attachments}) == 3
    assert {a["sha256"] for a in attachments} == {
        "0b8682e9a9df83f29d12e29339d87f8e546fcf7c1376841b65b24ea8e589e20e"
    }
    assert (
        event["merge_evidence"]
        in sgx_coverage(result, "C38U.SI")["attachment_evidence"]
    )
    pending = resolver.pending_events(result)
    if expected is None:
        assert pending == []
    else:
        assert len(pending) == 1
        assert pending[0]["status"] == expected
        assert pending[0]["components"] == event["components"]
        assert pending[0]["merge_evidence"] == event["merge_evidence"]
    assert (
        resolver.resolve({}, pd.DataFrame({"stock_code": ["C38U.SI"]}), as_of=as_of)
        == pending
    )


def test_repl_uses_official_time_not_input_order_or_amount_equality(replay):
    resolver, source = replay
    source.details["C38U.SI"].reverse()
    result = schedule(resolver, ("C38U.SI",), date(2026, 5, 1))
    event = next(e for e in result["events"] if set(e["component_refs"]) == APRIL_REFS)
    assert event["cash_per_share"] == 0.0398
    assert all(c["published_at"].startswith("2026-04-30T") for c in event["components"])
    assert {c["rate_status"] for c in event["components"]} == {"Actual Rate"}
    assert event["merge_evidence"]["proof"]["total_cents"] == "3.98"
    assert event["merge_evidence"]["proof"]["currency_basis"] == "official_attachment"
    assert sgx_coverage(result, "C38U.SI")["superseded_count"] == 3


@pytest.mark.parametrize("field", ["corporate action reference", "ex date", "pay date"])
def test_missing_required_field_fails_the_whole_symbol(replay, field):
    resolver, source = replay
    august(source)[0]["fields"].pop(field)
    assert_unavailable(resolver, "missing_field", field=field)


def test_capital_gross_is_valid_but_missing_both_rates_is_not(replay):
    resolver, source = replay
    capital = august(source)[0]
    assert RATE not in capital["fields"]
    capital["fields"].pop("gross rate (per share)")
    assert_unavailable(resolver, "missing_rate")


def test_missing_currency_is_not_inferred_from_market(replay):
    resolver, source = replay
    fields = august(source)[0]["fields"]
    fields["gross rate (per share)"] = ["0.0005"]
    assert_unavailable(resolver, "missing_currency")


@pytest.mark.parametrize(
    "value", ["SGD -1", "SGD 0", "SGD NaN", "SGD Inf", "SGD 0.1-0.2", "SGD 1.2.3"]
)
def test_bad_rate_is_not_a_numeric_prefix(replay, value):
    resolver, source = replay
    august(source)[0]["fields"]["gross rate (per share)"] = [value]
    assert_unavailable(resolver, "invalid_rate")


@pytest.mark.parametrize("value", ["SGD 0.019", "USD 0.018"])
def test_declared_and_gross_must_agree(replay, value):
    resolver, source = replay
    choice = august(source)[2]
    choice["fields"]["gross rate (per share)"] = [value] * 3
    assert_unavailable(resolver, "declared_gross_conflict")


@pytest.mark.parametrize(
    "field,value", [("pay date", "26/09/2026"), ("gross rate (per share)", "SGD 0.019")]
)
def test_choice_repeated_fields_may_repeat_but_not_conflict(replay, field, value):
    resolver, source = replay
    august(source)[2]["fields"][field][1] = value
    assert_unavailable(resolver, "conflicting_field", field=field)


@pytest.mark.parametrize("field", ["gross rate (per share)", "pay date"])
def test_missing_repeated_option_is_not_dropped(replay, field):
    resolver, source = replay
    august(source)[2]["fields"][field][1] = "N/A"
    assert_unavailable(resolver, "incomplete_repeated_field", field=field)


def test_float_underflow_is_not_zero_cash(replay):
    resolver, source = replay
    fields = g3b(source)["fields"]
    for field in (RATE, "gross rate (per share)"):
        fields[field] = ["SGD 0." + "0" * 400 + "1"]
    assert_unavailable(resolver, "invalid_rate", "G3B.SI")


@pytest.mark.parametrize("problem", ["missing", "read_failure", "same_time_conflict"])
def test_latest_replacement_never_falls_back(replay, problem):
    resolver, source = replay
    latest = next(d for d in source.details["C38U.SI"] if d["date"] == "2026-04-30")
    if problem == "missing":
        latest["fields"].pop("pay date")
        reason = "missing_field"
    elif problem == "read_failure":
        original = source.detail

        def read_detail(item):
            if item["url"] == latest["url"]:
                raise OSError("synthetic latest unreadable")
            return original(item)

        source.detail = read_detail
        reason = "source_read_failed"
    else:
        conflicting = deepcopy(latest)
        conflicting["fields"]["gross rate (per share)"] = ["SGD 0.9"]
        source.details["C38U.SI"].append(conflicting)
        reason = "conflicting_versions"
    assert_unavailable(resolver, reason)


@pytest.mark.parametrize(
    "problem",
    [
        "period",
        "record",
        "payment_type",
        "attachment",
        "overlapping_role",
        "incomplete_set",
    ],
)
def test_shared_dates_are_insufficient_to_add_components(replay, problem):
    resolver, source = replay
    capital = august(source)[0]
    if problem == "period":
        capital["fields"].pop("dividend/ distribution period")
        reason = "ambiguous_distribution_plan"
    elif problem == "record":
        capital["fields"]["record date"] = ["21/08/2026"]
        reason = "unproven_component_relationship"
    elif problem == "payment_type":
        capital["fields"]["payment type"] = ["Tax Exempted"]
        reason = "unproven_component_relationship"
    elif problem == "attachment":
        capital["attachments"] = []
        reason = "unproven_component_relationship"
    elif problem == "overlapping_role":
        extra = deepcopy(capital)
        extra["fields"]["corporate action reference"] = ["SYNTHETICOTHERREF"]
        source.details["C38U.SI"].append(extra)
        reason = "unproven_component_relationship"
    else:
        source.details["C38U.SI"].remove(capital)
        reason = "unproven_component_relationship"
    assert_unavailable(resolver, reason)


def test_explicit_different_periods_keep_same_date_same_amount_plans(replay):
    resolver, source = replay
    first = g3b(source)
    first["fields"]["dividend/ distribution period"] = ["01/01/2026 TO 30/06/2026"]
    second = deepcopy(first)
    second["fields"]["dividend/ distribution period"] = ["01/07/2026 TO 31/12/2026"]
    second["fields"]["corporate action reference"] = ["SYNTHETICSECONDPLAN"]
    source.details["G3B.SI"].append(second)
    result = schedule(resolver)
    pending = resolver.pending_events(result)
    assert len(pending) == 2
    assert len({e["plan_id"] for e in pending}) == 2
    assert [e["cash_per_share"] for e in pending] == [0.1314, 0.1314]
    assert (
        len(resolver.resolve({}, pd.DataFrame({"stock_code": ["G3B.SI"]}), as_of=AS_OF))
        == 2
    )


@pytest.mark.parametrize(
    "field", ["currency", "ex date", "pay date", "financial year end"]
)
def test_conflicting_candidate_fields_cannot_bypass_proof_as_singletons(replay, field):
    resolver, source = replay
    source.details["C38U.SI"] = august(source)
    for index, detail in enumerate(source.details["C38U.SI"]):
        if field == "currency":
            for key in (RATE, "gross rate (per share)"):
                if key in detail["fields"]:
                    detail["fields"][key] = [
                        value.replace("SGD", ("USD", "HKD", "SGD")[index])
                        for value in detail["fields"][key]
                    ]
        else:
            value = {
                "ex date": f"{17 + index}/08/2026",
                "pay date": f"{25 + index}/09/2026",
                "financial year end": f"31/12/{2024 + index}",
            }[field]
            detail["fields"][field] = [value] * len(detail["fields"][field])
    assert_unavailable(resolver, "unproven_component_relationship")
    assert source.website.calls == []


def test_cancellation_keeps_explicit_evidence_without_reviving_old_version(replay):
    resolver, source = replay
    old = deepcopy(g3b(source))
    cancelled = deepcopy(old)
    cancelled["date"] = "2026-12-01"
    cancelled["published_at"] = "2026-12-01T12:00:00+08:00"
    cancelled["fields"]["status"] = ["Cancelled"]
    for field in (RATE, "gross rate (per share)", "ex date", "pay date"):
        cancelled["fields"].pop(field)
    source.details["G3B.SI"].append(cancelled)
    result = schedule(resolver)
    tombstones = [e for e in result["events"] if e["cancelled"]]
    assert len(tombstones) == 1
    assert tombstones[0]["component_refs"] == ["SG261130DVCA91C9"]
    assert tombstones[0]["ex_date"] is None
    assert tombstones[0]["payment_date"] is None
    assert tombstones[0]["cash_per_share"] is None
    assert tombstones[0]["trigger_available"] is False
    assert resolver.pending_events(result) == []
    assert sgx_coverage(result, "G3B.SI")["cancelled_refs"] == ["SG261130DVCA91C9"]


def test_one_bad_symbol_does_not_erase_other_success_or_emit_partial_sum(replay):
    resolver, source = replay
    source.fail_ref = "SG260812DVCAO8O4"
    result = schedule(resolver, ("C38U.SI", "G3B.SI"))
    assert {e["code"] for e in result["events"]} == {"G3B.SI"}
    assert sgx_coverage(result, "C38U.SI")["status"] == "unavailable"
    assert sgx_coverage(result, "G3B.SI")["status"] == "available"
    assert resolver.pending_events(result)[0]["cash_per_share"] == 0.1314


class RawWebsite:
    """Only replay exact captured response bytes. No live auth/session token."""

    def __init__(self):
        self.documents = {
            d["url"]: d for d in read("manifest.json")["documents"] if d.get("url")
        }
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        response = requests.Response()
        document = self.documents[url]
        response.status_code, response.url = document["http_status"], url
        response._content = (FIXTURES / document["file"]).read_bytes()
        if document.get("redirect_url"):
            response.headers["Location"] = document["redirect_url"]
        return response


def test_full_official_fetch_detail_replay_and_empty_window(tmp_path, monkeypatch):
    config = {
        "storage": {"authority_root": str(tmp_path / "authority")},
        "point_in_time_data": {"output_dir": str(tmp_path / "pit")},
        "announcements": {"dividend_days": (AS_OF - date(2025, 12, 1)).days},
    }
    website = RawWebsite()
    provider = SGXDisclosureProvider(config, http=website)
    # Public-session discovery/auth is covered by test_sgx_disclosures; no token
    # is saved in source fixtures and this offline token never leaves this fake.
    provider._endpoints, provider._token = {}, "offline-test"
    resolver = DailyDividendEventResolver(config)
    monkeypatch.setattr(resolver, "_sgx_provider", lambda before_read=None: provider)
    result = schedule(resolver, ("C38U.SI", "G3B.SI", "XND.SI", "XUS.SI"))
    assert result["status"] == "available"
    assert [e["cash_per_share"] for e in resolver.pending_events(result)] == [0.1314]
    for code, count, candidates in [
        ("C38U.SI", 110, 12),
        ("G3B.SI", 61, 2),
        ("XND.SI", 12, 0),
        ("XUS.SI", 12, 0),
    ]:
        coverage = sgx_coverage(result, code)
        assert coverage["source_count"] == count
        assert coverage["candidate_count"] == candidates
        assert coverage["coverage_start"] == "2025-12-01"
        assert coverage["coverage_end"] == "2026-12-03"
        assert coverage["complete"] is True
        if not candidates:
            assert coverage["rows"] == 0
            assert coverage["reason"] == "no_matching_announcements"
    assert len([url for url in website.calls if "/FileOpen/" in url]) == 9
    assert len(sgx_coverage(result, "C38U.SI")["attachment_evidence"]) == 3
    assert "attachment_evidence" not in sgx_coverage(result, "G3B.SI")


def test_source_failure_and_empty_success_remain_distinct(replay):
    resolver, source = replay
    result = schedule(resolver, ("XND.SI",))
    assert sgx_coverage(result, "XND.SI")["status"] == "available"
    assert result["events"] == []
    source.fetch_failure = TimeoutError("synthetic failed query")
    assert_unavailable(resolver, "source_read_failed", "XND.SI")


def test_real_capture_hashes_and_pdf_component_evidence():
    manifest = read("manifest.json")
    for document in manifest["documents"]:
        assert (
            hashlib.sha256((FIXTURES / document["file"]).read_bytes()).hexdigest()
            == document["sha256"]
        )
    pdfs = list(FIXTURES.glob("*.pdf"))
    assert len(pdfs) == 3
    hashes = {hashlib.sha256(p.read_bytes()).hexdigest() for p in pdfs}
    assert len(hashes) == 3
    captures = [d for d in manifest["documents"] if d["file"].endswith(".pdf")]
    assert len(captures) == len({d["url"] for d in captures}) == 9
    assert len({d["original_file"] for d in captures}) == 9
    assert {d["file"] for d in captures} == {p.name for p in pdfs}
    assert {d["sha256"] for d in captures} == hashes
    for digest in hashes:
        group = [d for d in captures if d["sha256"] == digest]
        assert len(group) == 3
        assert len({d["file"] for d in group}) == 1
        assert all(d["duplicate_hash"] == digest for d in group)
        assert all(d["http_status"] == 200 and d["retrieved_at"] for d in group)
    text = (FIXTURES / "c38u_20260812_distribution_pdf.txt").read_text("utf-8")
    assert "2.04" in text and "1.80" in text and "0.19" in text and "0.05" in text


def test_sgx_provider_budget_reaches_individual_http_requests(tmp_path):
    resolver = DailyDividendEventResolver(
        {"storage": {"authority_root": str(tmp_path)}}
    )
    checks = []

    def budget():
        checks.append(True)
        if len(checks) > 1:
            raise TimeoutError("synthetic exhausted budget")
        return 1.0

    provider = resolver._sgx_provider(budget)
    transport = Mock()
    provider.http = transport
    response = Mock(status_code=200)
    transport.get.return_value = response
    provider._get("https://www.sgx.com/config/appconfig.json")
    assert 0 < transport.get.call_args.kwargs["timeout"] <= 1.0
    with pytest.raises(TimeoutError, match="exhausted"):
        provider._get("https://www.sgx.com/config/appconfig.json")
    assert transport.get.call_count == 1


def test_unknown_sgx_code_not_in_a_hardcoded_watchlist_still_routes(replay):
    resolver, source = replay
    source.details["NEW1.SI"] = []
    result = schedule(resolver, ("NEW1.SI",))
    assert sgx_coverage(result, "NEW1.SI")["status"] == "available"
    assert result["events"] == []


@pytest.mark.parametrize(
    "old,new,reason",
    [
        ("2.04 cents", "2.0400000001 cents", "attachment_rate_mismatch"),
        ("1.80 cents", "1.81 cents", "attachment_rate_mismatch"),
        ("2.04 cents", "-2.04 cents", "attachment_explicit_composition_missing"),
        ("2.04 cents", "2.04-2.05 cents", "attachment_explicit_composition_missing"),
        ("2.04 cents", "NaN cents", "attachment_explicit_composition_missing"),
        ("2.04 cents", "2.04 dollars", "attachment_explicit_composition_missing"),
        ("2.04 cents", "2.04", "attachment_explicit_composition_missing"),
        ("2.04 cents", "2.04 US cents", "attachment_currency_ambiguous"),
        ("0.19 cents", "0.19 US cents", "attachment_currency_ambiguous"),
        ("29 April 2026", "28 April 2026", "attachment_period_mismatch"),
        ("per Unit", "per ten Units", "attachment_explicit_composition_missing"),
        (
            "June 2026 (the",
            "June 2026, denominated in USD (the",
            "attachment_explicit_composition_missing",
        ),
        (
            "to determine entitlements",
            "not to determine entitlements",
            "attachment_explicit_composition_missing",
        ),
        (
            "This Distribution comprises",
            (
                "The following composition relates to a separate distribution. "
                "This Distribution comprises"
            ),
            "attachment_explicit_composition_missing",
        ),
        (
            "comprises the three",
            "may include the three",
            "attachment_explicit_composition_missing",
        ),
    ],
)
def test_notice_parser_rejects_ambiguous_or_inexact_claims(old, new, reason):
    text = (FIXTURES / "c38u_20260812_distribution_pdf.txt").read_text("utf-8")
    text = " ".join(text.split())
    members = [_sgx_component(d) for d in august(CapturedSource())]
    assert old in text
    with pytest.raises(_SGXDividendError) as caught:
        _sgx_notice_proof(text.replace(old, new), members)
    assert caught.value.reason == reason


def test_notice_parser_rejects_conflicting_declarations_in_one_pdf():
    text = (FIXTURES / "c38u_20260812_distribution_pdf.txt").read_text("utf-8")
    text = " ".join(text.split())
    members = [_sgx_component(d) for d in august(CapturedSource())]
    with pytest.raises(_SGXDividendError) as caught:
        _sgx_notice_proof(text + text.replace("2.04 cents", "2.05 cents"), members)
    assert caught.value.reason == "attachment_conflicting_declarations"


def test_identical_attachments_parse_once_and_reuse_material_cache(replay, monkeypatch):
    resolver, source = replay
    source.details["C38U.SI"] = august(source)
    from src.data_hub.pdf import read_pdf_material

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 3, tzinfo=tz)

    # Freeze observation timestamps to compare the entire cache replay exactly.
    monkeypatch.setattr("src.data.dividend_events.datetime", FixedDatetime)
    reader = Mock(wraps=read_pdf_material)
    monkeypatch.setattr(source.hub.parsed, "pdf_reader", reader)
    first = schedule(resolver, ("C38U.SI",), date(2026, 8, 19))
    assert first["status"] == "available"
    assert reader.call_count == 1
    assert len(source.website.calls) == 6  # Three initial URLs and their redirects.
    source.website.calls.clear()
    second = schedule(resolver, ("C38U.SI",), date(2026, 8, 19))
    assert first == second
    assert source.website.calls == []
    assert reader.call_count == 1


def test_cancelled_title_cannot_masquerade_as_an_active_new_notice(replay):
    resolver, source = replay
    g3b(source)["fields"]["announcement title"] = [
        "Cancellation of Mandatory Cash Dividend/ Distribution"
    ]
    assert_unavailable(resolver, "conflicting_cancellation_status", "G3B.SI")
    assert source.website.calls == []


@pytest.mark.parametrize("problem", ["incomplete", "empty", "image_page"])
def test_incomplete_attachment_text_is_not_proof(replay, monkeypatch, problem):
    resolver, source = replay
    source.details["C38U.SI"] = august(source)
    parsed = {"complete": True, "content": [{"type": "text", "text": ""}]}
    if problem == "incomplete":
        parsed["complete"] = False
    elif problem == "image_page":
        parsed["images"] = [{"page": 1}]
    else:
        parsed["content"] = []
    monkeypatch.setattr(source.hub, "ensure_parsed", lambda *args: parsed)
    assert_unavailable(resolver, "attachment_text_unavailable")


@pytest.mark.parametrize("failure", ["unreadable", "foreign_redirect", "different_pdf"])
def test_attachment_failure_is_atomic_and_retains_read_evidence(replay, failure):
    resolver, source = replay
    source.details["C38U.SI"] = august(source)
    url = source.details["C38U.SI"][0]["attachments"][0]["url"]
    document = source.website.documents[url]
    if failure == "unreadable":
        document["http_status"] = 503
        reason = "attachment_read_failed"
    elif failure == "foreign_redirect":
        document["redirect_url"] = "https://example.org/not-official.pdf"
        reason = "attachment_read_failed"
    else:
        target = source.website.documents[document["redirect_url"]]
        target["file"] = "attachment_b481daccde50f568.pdf"  # Actual April PDF.
        reason = "attachment_content_conflict"
    assert_unavailable(resolver, reason)
    evidence = resolver.sgx_dividend_coverage["C38U.SI"]["attachment_evidence"][0]
    assert evidence["reason"] == reason
    assert evidence["pdf_content_verified_at_runtime"] is False
    assert all(url.startswith("https://links.sgx.com/") for url in source.website.calls)
    if failure == "different_pdf":
        assert len(evidence["attachments"]) == 3
        assert len({a["sha256"] for a in evidence["attachments"]}) == 2


def test_text_rate_mismatch_removes_all_plans_but_other_symbol_continues(
    replay, monkeypatch
):
    resolver, source = replay
    parse = source.hub.ensure_parsed

    def corrupt_text(*args):
        parsed = deepcopy(parse(*args))
        for block in parsed["content"]:
            if block["type"] == "text":
                block["text"] = " ".join(block["text"].split()).replace(
                    "2.04 cents", "2.05 cents"
                )
        return parsed

    monkeypatch.setattr(source.hub, "ensure_parsed", corrupt_text)
    result = schedule(resolver, ("C38U.SI", "G3B.SI"))
    assert {e["code"] for e in result["events"]} == {"G3B.SI"}
    assert sgx_coverage(result, "C38U.SI")["reason"] == "attachment_rate_mismatch"
    assert sgx_coverage(result, "C38U.SI")["rows"] == 0
    assert sgx_coverage(result, "G3B.SI")["status"] == "available"
