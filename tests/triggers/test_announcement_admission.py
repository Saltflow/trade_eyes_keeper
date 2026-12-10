"""S3a offline acceptance. Identities/envelopes are synthetic.

P/N/B titles and URLs are read from the existing official PDF-derived fixture;
tests that put P and B in one round explicitly replay synthetic publication dates.
"""

import hashlib
import json
import sqlite3
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
import requests

from src.triggers.announcement_admission import (
    ActionRoute,
    AdmissionRule,
    SeriesEvidence,
    action_fingerprint,
    admit_announcements,
    apply_state_updates,
    business_fingerprint,
    business_url,
    document_event_id,
    empty_state,
    observation_key,
)
from src.triggers.announcement_collection import (
    CollectedDocument,
    RuleDocumentMatch,
    collect_announcements,
)
from src.triggers.announcement_dependencies import AnnouncementRuleBinding
from src.triggers.announcement_identity import (
    confirm_rule_identities,
    preview_rule_identities,
)
from src.triggers.announcement_keywords import (
    NORMALIZATION_VERSION,
    load_catalog,
    match_announcement,
)
from src.triggers.announcement_rule_schema import normalize_announcement_rule

SLOT = datetime.fromisoformat("2026-12-10T09:50:00+08:00")
DAY = SLOT.date()
VERSION = "asset-topics-2026-12-10-v2"
RECORDS = {
    "000958": {"market": "A", "security_type": "company", "exchange": "SZSE"},
    "AAPL": {"market": "US", "security_type": "company", "exchange": "NASDAQ"},
}


@pytest.fixture(autouse=True)
def forbid_network_db(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("S3a must not use network, DB or fetchers")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    from src.data.announcement_fetcher import AnnouncementFetcher

    monkeypatch.setattr(AnnouncementFetcher, "__init__", forbidden)


def rule(ref="r1:v1", key="owner/r1", *, symbol="000958", actions=None, **event):
    value = {
        "kind": "announcement.classified",
        "policy_version": "announcement_v1",
        "selection": "keyword",
        "keywords": ["资产注入"],
        "synonyms_version": "literal-only",
        "normalization_version": NORMALIZATION_VERSION,
        "symbols": [symbol],
        "keyword_fields": ["primaryDocDescription"] if symbol == "AAPL" else ["title"],
        **event,
    }
    spec = normalize_announcement_rule(
        {"event": value, "actions": actions or [{"kind": "daily"}]},
        catalog=load_catalog(VERSION) if value["synonyms_version"] == VERSION else None,
    )
    preview = preview_rule_identities(spec, {}, observed_at=SLOT, records=RECORDS)
    scope = confirm_rule_identities(
        preview,
        accepted=True,
        expected_preview_hash=preview.sha256,
        confirmed_by="synthetic-user",
        confirmed_at=SLOT,
    )
    binding = AnnouncementRuleBinding(ref, spec, scope)
    routes = tuple(
        ActionRoute(action_fingerprint(a), "authenticated/" + a["kind"])
        for a in spec.to_dict()["actions"]
    )
    return AdmissionRule(binding, key, routes)


def document(
    *rules,
    id="d1",
    title="资产注入公告",
    day=DAY,
    published=None,
    slot=SLOT,
    raw_extra=None,
    url=None,
    **changes,
):
    identity = rules[0].binding.identities.identities[0]
    row = {"title": title, "date": day.isoformat(), **(raw_extra or {})}
    raw = json.dumps(row, ensure_ascii=False, sort_keys=True)
    return CollectedDocument(
        canonical_symbol=identity.canonical_symbol,
        source=identity.source,
        title=title,
        publication_date=day,
        published_at=published,
        time_precision="timestamp" if published else "date",
        url=url or "https://example.test/" + id,
        document_id=id,
        id_basis="synthetic",
        content_hash=hashlib.sha256(raw.encode()).hexdigest(),
        identity_hashes=tuple(
            sorted({r.binding.identities.identities[0].sha256 for r in rules})
        ),
        first_seen=slot,
        coverage="complete",
        error=None,
        raw_json=raw,
        **changes,
    )


def matched(rule, doc):
    identity = rule.binding.identities.identities[0]
    raw = json.loads(doc.raw_json)
    result = match_announcement(
        rule.binding.spec.selection,
        market=identity.market,
        title=doc.title,
        primary_doc_description=raw.get("primaryDocDescription"),
        field="primaryDocDescription" if "primaryDocDescription" in raw else "title",
        form=raw.get("form"),
    )
    return RuleDocumentMatch(
        rule.binding.rule_ref,
        doc.source,
        doc.canonical_symbol,
        doc.document_id,
        doc.content_hash,
        identity.sha256,
        result,
    )


def run(rules, docs, *, slot=SLOT, state=None, **kwargs):
    return admit_announcements(
        docs,
        [matched(r, d) for r in rules for d in docs],
        rules,
        slot_at=slot,
        state=state,
        **kwargs,
    )


def statuses(result):
    return [d.status for d in result.decisions]


def updates(result, table):
    return result.state_updates.to_dict()[table]


def fixtures():
    path = Path(__file__).parents[1] / "fixtures/announcements/000958/metadata.json"
    return {
        r["purpose"]: r
        for r in json.loads(path.read_text(encoding="utf-8"))["announcements"]
    }


def test_real_p_b_same_round_one_batch_n_no_match():
    r = rule(topics=["asset_injection"], keywords=[], synonyms_version=VERSION)
    data = fixtures()
    # Real titles; synthetic same-day envelope to test same-round P/B merging.
    docs = [
        document(r, id=k, title=data[k]["title"], url=data[k]["source_url"])
        for k in "PNB"
    ]
    result = run([r], docs)
    by_id = {d.document_id: d for d in result.decisions}
    assert by_id["P"].status == by_id["B"].status == "immediate"
    assert by_id["P"].batch_id == by_id["B"].batch_id
    assert by_id["P"].due_at == by_id["B"].due_at
    assert by_id["N"].status == "rejected"
    assert by_id["N"].reasons == ("keyword_not_matched",)
    assert by_id["P"].match.matched_alias_ids
    assert any(h.code == "unlock_follow_up" for h in by_id["B"].match.stage_hints)
    assert all(e.raw_fragment in data["B"]["title"] for e in by_id["B"].match.evidence)
    assert len(updates(result, "quotas")) == len(updates(result, "batches")) == 1
    batch = next(iter(updates(result, "batches").values()))
    assert len(batch["members"]) == 2
    assert all(m["decision"]["match"]["matched_alias_ids"] for m in batch["members"])
    assert len(updates(result, "occurrences")) == 2


@pytest.mark.parametrize("purpose", ["P", "B"])
def test_actual_fixture_publication_day_is_immediate(purpose):
    r = rule(topics=["asset_injection"], keywords=[], synonyms_version=VERSION)
    row = fixtures()[purpose]
    day = date.fromisoformat(row["publication_date"])
    slot = SLOT.replace(year=day.year, month=day.month, day=day.day)
    doc = document(
        r,
        id=row["announcement_id"],
        title=row["title"],
        day=day,
        slot=slot,
        url=row["source_url"],
    )
    assert statuses(run([r], [doc], slot=slot)) == ["immediate"]


@pytest.mark.parametrize(
    "age,status",
    [
        (timedelta(microseconds=-1), "rejected"),
        (timedelta(0), "immediate"),
        (timedelta(hours=24) - timedelta(microseconds=1), "waiting"),
        (timedelta(hours=24), "waiting"),
        (timedelta(hours=24, microseconds=1), "expired"),
    ],
)
def test_precise_inclusive_24_hours(age, status):
    r = rule()
    pub = SLOT
    first = pub + age
    doc = document(r, published=pub, slot=first)
    result = run([r], [doc], slot=first)
    assert statuses(result) == [status]
    if status in {"rejected", "expired"}:
        assert not updates(result, "quotas") and not updates(result, "occurrences")
        assert result.diagnostics


@pytest.mark.parametrize(
    "seen,status",
    [
        ("2026-12-09T23:59:59.999999+08:00", "rejected"),
        ("2026-12-10T00:00:00+08:00", "immediate"),
        ("2026-12-11T23:59:59.999999+08:00", "waiting"),
        ("2026-12-12T00:00:00+08:00", "expired"),
    ],
)
def test_date_source_D_plus_2_exclusive(seen, status):
    r = rule()
    assert statuses(run([r], [document(r)], slot=datetime.fromisoformat(seen))) == [
        status
    ]


def test_source_date_us_differs_from_shanghai_date_and_dst():
    r = rule(symbol="AAPL", keywords=["asset purchase"])
    # NY still Dec 10, Shanghai already Dec 11: date-only is same-source-day.
    doc = document(
        r, title="8-K", raw_extra={"primaryDocDescription": "Asset purchase agreement"}
    )
    slot = datetime.fromisoformat("2026-12-11T02:00:00+08:00")
    assert statuses(run([r], [doc], slot=slot)) == ["immediate"]
    cutoff = datetime.fromisoformat("2026-12-12T00:00:00-05:00")
    assert statuses(run([r], [doc], slot=cutoff - timedelta(microseconds=1))) == [
        "waiting"
    ]
    assert statuses(run([r], [doc], slot=cutoff)) == ["expired"]
    # DST ends Nov 1: D+2 local midnight spans 49 hours, not an invented 48h.
    dst_doc = document(
        r,
        title="8-K",
        day=date(2026, 10, 31),
        raw_extra={"primaryDocDescription": "Asset purchase agreement"},
    )
    end = datetime.fromisoformat("2026-11-02T00:00:00-05:00")
    assert statuses(run([r], [dst_doc], slot=end - timedelta(microseconds=1))) == [
        "waiting"
    ]
    assert statuses(run([r], [dst_doc], slot=end)) == ["expired"]


def test_precise_same_day_uses_shanghai_not_source_date():
    r = rule(symbol="AAPL", keywords=["purchase"])
    pub = datetime.fromisoformat("2026-12-10T10:00:00-05:00")
    doc = document(
        r,
        title="8-K",
        published=pub,
        raw_extra={"primaryDocDescription": "purchase agreement"},
    )
    seen = datetime.fromisoformat("2026-12-11T01:00:00+08:00")
    result = run([r], [doc], slot=seen)
    assert statuses(result) == ["waiting"]
    assert datetime.fromisoformat(result.decisions[0].due_at) == datetime.fromisoformat(
        "2026-12-12T09:50:00+08:00"
    )


def test_late_documents_merge_next_discovery_day_not_publication_or_today():
    r = rule()
    # Saturday 08:00, prior Friday publications; wait until Sunday, not Monday.
    seen = datetime.fromisoformat("2026-12-12T08:00:00+08:00")
    docs = [
        document(r, id=str(i), title=f"资产注入进展{i}", day=date(2026, 12, 11))
        for i in range(2)
    ]
    result = run([r], docs, slot=seen)
    assert statuses(result) == ["waiting", "waiting"]
    assert len({d.batch_id for d in result.decisions}) == 1
    assert datetime.fromisoformat(result.decisions[0].due_at) == datetime.fromisoformat(
        "2026-12-13T09:50:00+08:00"
    )
    assert not updates(result, "quotas")


def test_same_round_batch_then_later_round_waits_once_for_all():
    r = rule()
    docs = [document(r, id=str(i), title=f"资产注入事项{i}") for i in range(4)]
    first = run([r], docs[:2])
    assert statuses(first) == ["immediate", "immediate"]
    assert len(updates(first, "quotas")) == len(updates(first, "batches")) == 1
    state = apply_state_updates(None, first.state_updates)
    later = run([r], docs[2:], slot=SLOT + timedelta(hours=1), state=state)
    assert statuses(later) == ["waiting", "waiting"]
    assert len({d.batch_id for d in later.decisions}) == 1
    assert all(d.reasons == ("daily_quota_occupied",) for d in later.decisions)
    assert not updates(later, "quotas")
    assert datetime.fromisoformat(later.decisions[0].due_at) == SLOT.replace(day=11)


def test_same_round_same_day_and_late_have_separate_batches():
    r = rule()
    docs = [
        document(r, id="same"),
        document(r, id="late", title="资产注入进展", day=date(2026, 12, 9)),
    ]
    result = run([r], docs)
    assert set(statuses(result)) == {"immediate", "waiting"}
    assert len(updates(result, "batches")) == 2 and len(updates(result, "quotas")) == 1


def test_state_first_seen_wins_and_is_never_refreshed_from_collection():
    r = rule()
    pub = SLOT - timedelta(hours=23)
    doc = document(r, published=pub, day=pub.date(), slot=SLOT + timedelta(days=20))
    event = document_event_id(doc)
    state = empty_state()
    key = observation_key(r.rule_key, event)
    state["observations"][key] = {"first_seen": SLOT.isoformat(), "raw_hashes": []}
    result = run([r], [doc], state=state, slot=SLOT + timedelta(days=3))
    assert statuses(result) == ["waiting"]  # 24h applies to admission observation.
    assert datetime.fromisoformat(result.decisions[0].first_seen) == SLOT
    assert datetime.fromisoformat(result.decisions[0].due_at) == SLOT.replace(day=11)
    assert (
        datetime.fromisoformat(updates(result, "observations")[key]["first_seen"])
        == SLOT
    )
    # Absent persisted observation uses slot, never CollectedDocument.first_seen.
    assert statuses(run([r], [doc], slot=SLOT + timedelta(days=3))) == ["expired"]


def test_first_seen_is_rule_scoped_not_inherited_from_another_rule():
    old, new = rule(), rule("r2:v1", "owner/r2")
    doc = document(old, new, published=SLOT)
    state = apply_state_updates(None, run([old], [doc]).state_updates)
    later = run([new], [doc], state=state, slot=SLOT + timedelta(hours=25))
    assert statuses(later) == ["expired"]


def test_stable_keys_preserve_dedup_first_seen_across_revision_refs():
    r = rule()
    doc = document(r)
    first = run([r], [doc])
    state = apply_state_updates(None, first.state_updates)
    revised = replace(r, binding=replace(r.binding, rule_ref="r1:v999"))
    result = run([revised], [doc], state=state, slot=SLOT + timedelta(hours=1))
    assert statuses(result) == ["suppressed"]
    assert result.decisions[0].reasons == ("duplicate_occurrence",)
    assert result.decisions[0].occurrence_key == first.decisions[0].occurrence_key
    assert result.decisions[0].first_seen == first.decisions[0].first_seen
    assert not any(result.state_updates.to_dict().values())


@pytest.mark.parametrize(
    "change",
    [
        {"fetched_at": "different"},
        {"observed_at": "different"},
        {"raw_source_time": "different"},
        {"adapter_version": "v999"},
        {"coverage_start": "different", "coverage_status": "incomplete"},
        {"exchange": "transport-value"},
        {"stock_code": "transport-value"},
        {"source_sha256": "different"},
    ],
)
def test_transport_changes_never_create_revision(change):
    r = rule()
    doc = document(r)
    state = apply_state_updates(None, run([r], [doc]).state_updates)
    changed = document(r, raw_extra=change)
    assert changed.content_hash != doc.content_hash
    assert business_fingerprint(changed) == business_fingerprint(doc)
    result = run([r], [changed], state=state, slot=SLOT + timedelta(hours=1))
    assert statuses(result) == ["suppressed"]
    assert result.decisions[0].reasons == ("duplicate_occurrence",)
    assert not updates(result, "versions") and not updates(result, "quotas")
    assert next(iter(updates(result, "observations").values()))["raw_hashes"] == sorted(
        [doc.content_hash, changed.content_hash]
    )


def test_business_url_canonicalization_is_conservative():
    assert (
        business_url("HTTPS://EXAMPLE.test:443/a?z=2&id=1&utm_source=x#page=2")
        == "https://example.test/a?id=1&z=2"
    )
    assert business_url("https://example.test/a?id=2") != business_url(
        "https://example.test/a?id=1"
    )
    assert business_url("https://example.test/a?version=2") != business_url(
        "https://example.test/a?version=1"
    )
    with pytest.raises(ValueError, match="invalid_business_url"):
        business_url("file:///local")


def test_formatting_and_url_noise_do_not_change_event():
    r = rule()
    doc = document(r, title="资产注入 ABC", url="https://example.test/a?id=1")
    changed = replace(doc, title="資產注入 ＡＢＣ", url=doc.url + "&utm_source=x#p1")
    assert document_event_id(changed) == document_event_id(doc)
    assert business_fingerprint(
        replace(doc, url=doc.url + "&version=2")
    ) != business_fingerprint(doc)


def test_business_revision_and_stage_change_create_new_event():
    r = rule()
    doc = document(r)
    state = apply_state_updates(None, run([r], [doc]).state_updates)
    correction = document(r, title="资产注入公告更正")
    result = run([r], [correction], state=state, slot=SLOT + timedelta(hours=1))
    assert statuses(result) == ["waiting"]  # Revision bypasses dedup, not quota.
    assert "business_fingerprint_revision" in result.decisions[0].reasons
    assert "stage_changed" in result.decisions[0].reasons
    assert document_event_id(correction) != document_event_id(doc)
    assert len(updates(result, "occurrences")) == 1


def test_revision_business_url_bypasses_exact_title_cooldown_without_sliding():
    r = rule()
    doc = document(r)
    state = apply_state_updates(None, run([r], [doc]).state_updates)
    revised = document(r, url=doc.url + "?version=2")
    result = run([r], [revised], state=state, slot=SLOT + timedelta(hours=1))
    assert statuses(result) == ["waiting"]
    assert "revision_or_stage_bypasses_cooldown" in result.decisions[0].reasons
    assert not updates(result, "cooldowns")


@pytest.mark.parametrize(
    "delta,status",
    [
        (timedelta(days=7) - timedelta(microseconds=1), "suppressed"),
        (timedelta(days=7), "immediate"),
        (timedelta(days=7, microseconds=1), "immediate"),
    ],
)
def test_fixed_seven_day_cooldown_boundary(delta, status):
    r = rule()
    state = apply_state_updates(None, run([r], [document(r)]).state_updates)
    now = SLOT + delta
    repeated = document(r, id="new-document", day=now.date())
    result = run([r], [repeated], slot=now, state=state)
    assert statuses(result) == [status]
    if status == "suppressed":
        assert not updates(result, "quotas") and not updates(result, "cooldowns")
        decision = result.decisions[0]
        assert decision.cooldown_key in state["cooldowns"]
        assert datetime.fromisoformat(decision.cooldown_until) == SLOT + timedelta(
            days=7
        )
        assert decision.series_evidence_reference == "exact_title_equality"
        persisted = apply_state_updates(state, result.state_updates)
        replay = run([r], [repeated], state=persisted, slot=now + timedelta(days=1))
        assert replay.decisions[0].reasons == ("duplicate_occurrence",)


def test_different_titles_not_suppressed_and_cooldown_configurable():
    r = rule()
    state = apply_state_updates(None, run([r], [document(r)]).state_updates)
    other = document(r, id="other", title="资产注入另一独立项目")
    assert statuses(run([r], [other], slot=SLOT + timedelta(hours=1), state=state)) == [
        "waiting"
    ]
    no_cooldown = rule(series_cooldown_seconds=0)
    docs = [document(no_cooldown, id=str(i)) for i in range(2)]
    result = run([no_cooldown], docs)
    assert statuses(result) == ["immediate", "immediate"]
    assert not updates(result, "cooldowns")


def test_suppressed_documents_do_not_enter_batch_or_consume_quota():
    r = rule()
    docs = [
        document(r, id="a"),
        document(r, id="b"),
        document(r, id="c", title="资产注入其他事项"),
    ]
    result = run([r], docs)
    assert statuses(result) == ["immediate", "suppressed", "immediate"]
    assert result.decisions[1].batch_id is None
    assert len(updates(result, "quotas")) == 1
    assert len(next(iter(updates(result, "batches").values()))["members"]) == 2


def test_proven_series_and_new_stage_bypass_without_extending_cooldown():
    r = rule()
    doc = document(r)
    proof = SeriesEvidence(
        "cninfo", "000958", "d1", "project-1", "synthetic official relation", True
    )
    state = apply_state_updates(
        None, run([r], [doc], series_evidence=[proof]).state_updates
    )
    repeated = document(r, id="d2", title="资产注入另一描述")
    result = run(
        [r],
        [repeated],
        slot=SLOT + timedelta(hours=1),
        state=state,
        series_evidence=[replace(proof, document_id="d2")],
    )
    assert statuses(result) == ["suppressed"]
    new_stage = document(r, id="d3", title="资产注入解除限售上市公告")
    progressed = run(
        [r],
        [new_stage],
        slot=SLOT + timedelta(hours=2),
        state=state,
        series_evidence=[replace(proof, document_id="d3")],
    )
    assert statuses(progressed) == ["waiting"]
    assert "stage_changed" in progressed.decisions[0].reasons
    before = next(iter(state["cooldowns"].values()))
    after = next(iter(updates(progressed, "cooldowns").values()))
    assert (
        before["started_at"] == after["started_at"]
        and before["until"] == after["until"]
    )
    with pytest.raises(ValueError, match="confirmed_series_evidence_required"):
        run([r], [doc], series_evidence=[replace(proof, confirmed=False)])


def test_us_generic_form_label_is_not_repeat_series_proof():
    r = rule(symbol="AAPL", keywords=["purchase"])
    docs = [
        document(
            r,
            id=str(i),
            title="8-K",
            raw_extra={"primaryDocDescription": f"purchase of project {i}"},
        )
        for i in range(2)
    ]
    result = run([r], docs, slot=SLOT.replace(hour=22))
    assert statuses(result) == ["immediate", "immediate"]
    assert not updates(result, "cooldowns")
    assert all("no_proven_series" in d.reasons for d in result.decisions)


def test_multiple_rules_and_authenticated_action_routes_are_independent():
    r1 = rule(actions=[{"kind": "daily"}, {"kind": "brief"}])
    r2 = rule("r2:v1", "owner/r2")
    doc = document(r1, r2)
    result = run([r1, r2], [doc])
    assert statuses(result) == ["immediate"] * 3
    assert (
        len(updates(result, "batches"))
        == len(updates(result, "quotas"))
        == len(updates(result, "occurrences"))
        == 3
    )
    assert len(updates(result, "cooldowns")) == 3
    # A newly authenticated destination does not inherit another route's dedup.
    state = apply_state_updates(None, result.state_updates)
    new_route = replace(
        r2, routes=(replace(r2.routes[0], route_key="authenticated/new"),)
    )
    assert statuses(
        run([new_route], [doc], state=state, slot=SLOT + timedelta(hours=1))
    ) == ["immediate"]


@pytest.mark.parametrize(
    "case",
    [
        "missing_key",
        "empty_key",
        "missing_route",
        "empty_route",
        "wrong_action",
        "duplicate_route",
        "duplicate_action",
    ],
)
def test_missing_empty_or_conflicting_keys_reject_rule_without_updates(case):
    r = rule()
    route = r.routes[0]
    variants = {
        "missing_key": replace(r, rule_key=None),
        "empty_key": replace(r, rule_key=" "),
        "missing_route": replace(r, routes=()),
        "empty_route": replace(r, routes=(replace(route, route_key=""),)),
        "wrong_action": replace(r, routes=(replace(route, action_hash="unknown"),)),
        "duplicate_route": replace(r, routes=(route, route)),
        "duplicate_action": replace(
            r, routes=(route, replace(route, route_key="other"))
        ),
    }
    result = run([variants[case]], [document(r)])
    assert statuses(result) == ["rejected"] and result.diagnostics
    assert not any(result.state_updates.to_dict().values())


def test_conflicting_stable_rule_identity_rejects_both_refs():
    r = rule()
    conflict = replace(r, binding=replace(r.binding, rule_ref="other-ref"))
    result = run([r, conflict], [document(r)])
    assert statuses(result) == ["rejected", "rejected"]
    assert all(d.reasons == ("conflicting_stable_rule_key",) for d in result.decisions)


def test_persisted_route_cannot_be_reused_for_different_action():
    r = rule()
    state = apply_state_updates(None, run([r], [document(r)]).state_updates)
    changed = rule(actions=[{"kind": "brief"}])
    changed = replace(
        changed, routes=(replace(changed.routes[0], route_key=r.routes[0].route_key),)
    )
    result = run([changed], [document(changed)], state=state)
    assert statuses(result) == ["rejected"]
    assert result.decisions[0].reasons == ("persisted_action_route_conflict",)


def test_confirmation_current_spec_and_frozen_match_are_required():
    r = rule()
    doc = document(r)
    bad = replace(r, binding=replace(r.binding, identities=None))
    result = admit_announcements([doc], [matched(r, doc)], [bad], slot_at=SLOT)
    assert statuses(result) == ["rejected"]
    changed_spec = rule(keywords=["注入"])
    stale = replace(
        changed_spec,
        binding=replace(changed_spec.binding, identities=r.binding.identities),
    )
    assert statuses(run([stale], [doc])) == ["rejected"]
    match = matched(r, doc)
    forged = replace(
        match, result=replace(match.result, synonyms_version="unpublished")
    )
    result = admit_announcements([doc], [forged], [r], slot_at=SLOT)
    assert result.decisions[0].reasons == ("frozen_keyword_selection_mismatch",)


def test_partial_coverage_keeps_valid_document_and_diagnostic():
    r = rule()
    doc = replace(document(r), coverage="incomplete", error="pagination truncated")
    result = run([r], [doc])
    assert statuses(result) == ["immediate"]
    assert any(d.code == "source_coverage_incomplete" for d in result.diagnostics)


def test_duplicate_same_input_no_extra_batch_quota_and_closed_round():
    r = rule()
    doc = document(r)
    result = run([r], [doc, doc], round_key="round-1")
    assert statuses(result) == ["immediate", "suppressed"]
    assert len(updates(result, "quotas")) == len(updates(result, "batches")) == 1
    state = apply_state_updates(None, result.state_updates)
    new_doc = document(r, id="new", title="资产注入新事项")
    extra = run([r], [new_doc], state=state, round_key="round-1")
    assert extra.decisions[0].reasons == ("round_already_frozen",)
    assert not updates(extra, "quotas") and not updates(extra, "occurrences")


def test_determinism_input_immutability_serialization_and_stale_update_rejection():
    r = rule()
    docs = [document(r, id=str(i), title=f"资产注入项目{i}") for i in range(3)]
    state = empty_state()
    before = deepcopy(state)
    result = run([r], docs, state=state)
    assert result == run([r], list(reversed(docs)), state=state)
    assert state == before
    json.dumps(result.to_dict(), allow_nan=False)
    changed = apply_state_updates(state, result.state_updates)
    assert state == before
    with pytest.raises(ValueError, match="stale_admission_state_snapshot"):
        apply_state_updates(changed, result.state_updates)
    replay = run([r], docs, state=changed)
    assert statuses(replay) == ["suppressed"] * 3
    assert not any(replay.state_updates.to_dict().values())


@pytest.mark.parametrize(
    "event", [{"day_offsets": [1]}, {"notify_at": "19:00"}, {"report_period": "2026Q3"}]
)
def test_outside_s3a_schedule_fails_explicitly(event):
    r = rule(**event)
    result = run([r], [document(r)])
    assert statuses(result) == ["rejected"]
    assert result.decisions[0].reasons == (
        "unsupported_s3a_schedule_or_once_or_report_period",
    )


def test_naive_clock_and_invalid_state_fail_closed():
    with pytest.raises(ValueError, match="aware_admission_timestamp_required"):
        run([], [], slot=SLOT.replace(tzinfo=None))
    with pytest.raises(ValueError, match="invalid_admission_state_version"):
        run([], [], state={})
    assert not run([], []).decisions


def test_real_s2_output_enters_pure_engine_with_injected_fetch_only():
    r = rule(topics=["asset_injection"], keywords=[], synonyms_version=VERSION)
    row = fixtures()["P"]
    # P really was dated Jan 10; Saturday 10:00 is an authorized A-only slot.
    slot = datetime.fromisoformat("2026-01-10T10:00:00+08:00")
    calls = []

    def fetch(codes, start, end):
        calls.append((codes, start, end))
        return {
            "000958": {
                "available": True,
                "items": [row],
                "error": None,
                "coverage_start": start,
                "coverage_end": end,
                "coverage_status": "complete",
            }
        }

    collection = collect_announcements({}, [r.binding], slot_at=slot, fetch=fetch)
    result = admit_announcements(
        collection.documents, collection.matches, [r], slot_at=slot
    )
    assert calls == [(["000958"], date(2026, 1, 9), date(2026, 1, 10))]
    assert statuses(result) == ["immediate"]
    assert result.decisions[0].match.matched_alias_ids == (
        "asset_injection.share_purchase",
    )
    assert result.decisions[0].raw_content_hash == collection.documents[0].content_hash


def test_literal_selection_same_catalog_versions_cannot_borrow_other_terms():
    original, changed = rule(), rule(keywords=["无关词"])
    doc = document(original, changed)
    result = admit_announcements(
        [doc], [matched(original, doc)], [changed], slot_at=SLOT
    )
    assert result.decisions[0].reasons == ("match_term_outside_frozen_selection",)
    assert not any(result.state_updates.to_dict().values())


def test_later_round_other_rule_keeps_own_empty_quota():
    r1, r2 = rule(), rule("r2:v1", "owner/r2")
    old = document(r1, r2)
    state = apply_state_updates(None, run([r1], [old]).state_updates)
    new = document(r1, r2, id="new", title="资产注入新项目")
    result = run([r1, r2], [new], state=state, slot=SLOT + timedelta(hours=1))
    assert statuses(result) == ["waiting", "immediate"]
    assert len(updates(result, "quotas")) == 1


def test_nonmatching_observation_survives_keyword_revision():
    r = rule(keywords=["无关词"])
    doc = document(r, published=SLOT)
    initial = run([r], [doc])
    assert initial.decisions[0].reasons == ("keyword_not_matched",)
    state = apply_state_updates(None, initial.state_updates)
    changed = rule(ref="r1:v2")
    refreshed = document(changed, published=SLOT)
    later = run([changed], [refreshed], state=state, slot=SLOT + timedelta(hours=25))
    assert statuses(later) == ["waiting"]
    assert datetime.fromisoformat(later.decisions[0].first_seen) == SLOT
    assert datetime.fromisoformat(later.decisions[0].due_at) == SLOT.replace(day=11)


@pytest.mark.parametrize(
    "field,value",
    [
        ("published_at", SLOT + timedelta(minutes=1)),
        ("publication_date", date(2026, 12, 11)),
    ],
)
def test_rejected_future_evidence_never_takes_quota_or_cooldown(field, value):
    r = rule()
    doc = (
        document(r, published=value)
        if field == "published_at"
        else document(r, day=value)
    )
    result = run([r], [doc])
    assert statuses(result) == ["rejected"]
    assert not updates(result, "quotas") and not updates(result, "cooldowns")
    assert not updates(result, "occurrences")


def test_paused_rule_does_not_create_observations():
    r = rule()
    paused = replace(r, binding=replace(r.binding, state="paused"))
    result = run([paused], [document(r)])
    assert result.decisions[0].reasons == ("rule_not_active",)
    assert not any(result.state_updates.to_dict().values())


def test_corrupt_first_seen_record_cannot_silently_reset_clock():
    r = rule()
    doc = document(r)
    state = empty_state()
    state["observations"][observation_key(r.rule_key, document_event_id(doc))] = {}
    with pytest.raises(ValueError, match="state_first_seen_missing"):
        run([r], [doc], state=state)
