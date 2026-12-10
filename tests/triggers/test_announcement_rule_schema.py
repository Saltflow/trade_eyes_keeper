"""S1 offline contract. Synthetic rules; P1a audited alias data stays unchanged."""

import json
import sqlite3
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
import requests

from src.triggers.announcement_keywords import (
    NORMALIZATION_VERSION,
    load_catalog,
    match_announcement,
)
from src.triggers.announcement_rule_schema import normalize_announcement_rule
from src.triggers.models import normalize_spec

VERSION = "asset-topics-2026-12-10-v2"


@pytest.fixture(autouse=True)
def prohibit_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("S1 must not use network or DB")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)


def rule(**event):
    return {
        "event": {
            "kind": "announcement.classified",
            "policy_version": "announcement_v1",
            "selection": "keyword",
            "keywords": ["资产注入"],
            "synonyms_version": "literal-only",
            "normalization_version": NORMALIZATION_VERSION,
            **event,
        }
    }


def test_defaults_and_optional_contract_fields():
    result = normalize_announcement_rule(rule())
    spec = result.to_dict()
    event = spec["event"]
    assert spec["actions"] == [{"kind": "daily", "payload": {}}]
    assert spec["match_policy"] == "edge"
    assert event["day_offsets"] == [0]
    assert event["timezone"] == "Asia/Shanghai"
    assert event["series_cooldown_seconds"] == 604800
    assert not event["include_routine"] and not event["include_unknown"]
    assert event["exclude_ah_overseas"]
    assert "notify_at" not in event and "symbols" not in event
    assert "day_after_time" not in event and result.symbols is None
    expanded = normalize_announcement_rule(
        rule(
            include_routine=True,
            include_unknown=True,
            exclude_ah_overseas=False,
            series_cooldown_seconds=0,
            day_offsets=[3, 0, 3],
            notify_at="11:00",
            offset_times={"3": "14:00"},
            report_period="2026Q3",
            keyword_fields=["title", "primaryDocDescription"],
        )
    ).to_dict()["event"]
    assert expanded["day_offsets"] == [0, 3]
    assert expanded["series_cooldown_seconds"] == 0
    assert expanded["offset_times"] == {"3": "14:00"}


@pytest.mark.parametrize(
    "field",
    [
        "kind",
        "policy_version",
        "selection",
        "synonyms_version",
        "normalization_version",
    ],
)
def test_required_fields(field):
    value = rule()
    del value["event"][field]
    with pytest.raises(ValueError):
        normalize_announcement_rule(value)


@pytest.mark.parametrize("selection", ["category", "both", "subtypes", "all"])
def test_classifier_is_explicitly_disabled(selection):
    with pytest.raises(ValueError, match="^category_classifier_not_enabled$"):
        normalize_announcement_rule(rule(selection=selection))


@pytest.mark.parametrize(
    "changes",
    [
        {"policy_version": "future"},
        {"keywords": []},
        {"keywords": [""]},
        {"keywords": ["  "]},
        {"keywords": "资产注入"},
        {"keywords": ["asset*"]},
        {"topics": [None]},
        {"symbols": []},
        {"symbols": ["*"]},
        {"symbols": "000958"},
        {"symbols": [958]},
        {"synonyms_version": "unpublished"},
        {"normalization_version": "future"},
        {"categories": ["C13"]},
        {"document_subtypes": ["us.nport"]},
        {"match_operator": "AND"},
        {"day_after_time": "09:50"},
        {"include_routine": 1},
        {"include_unknown": "false"},
        {"exclude_ah_overseas": None},
        {"series_cooldown_seconds": -1},
        {"series_cooldown_seconds": True},
        {"series_cooldown_seconds": 1.5},
        {"timezone": "UTC"},
        {"day_offsets": []},
        {"day_offsets": [True]},
        {"day_offsets": [-1]},
        {"day_offsets": [366]},
        {"day_offsets": [0.0]},
        {"offset_times": {"1": "10:00"}},
        {"offset_times": {"00": "10:00"}},
        {"notify_at": "24:00"},
        {"report_period": " "},
        {"keyword_fields": []},
        {"keyword_fields": ["body"]},
        {"catalog_hash": "forged"},
        {"alias_locks": [["fake", "hash"]]},
        {"expanded_terms": []},
    ],
)
def test_invalid_event_matrix(changes):
    with pytest.raises((ValueError, TypeError)):
        normalize_announcement_rule(rule(**changes))


@pytest.mark.parametrize(
    "changes",
    [
        {"condition": {"field": "quotes.000958.last", "op": "gt", "value": 1}},
        {"schedule": {"kind": "daily", "at": "10:00"}},
        {"cooldown_seconds": 1},
        {"actions": []},
        {"actions": [{"kind": "reminder"}]},
        {"actions": [{"kind": "optimize"}]},
        {"actions": [{"kind": "daily", "payload": []}]},
        {"match_policy": "invalid"},
    ],
)
def test_invalid_top_level_matrix(changes):
    with pytest.raises((ValueError, TypeError)):
        normalize_announcement_rule({**rule(), **changes})


def test_freeze_reorder_dedup_roundtrip_and_immutable_projection():
    catalog = load_catalog(VERSION)
    a = normalize_announcement_rule(
        rule(
            keywords=["B", "A", "A"],
            topics=["资产注入", "asset_injection"],
            symbols=["000958", "700.HK", "00700", "BRK.B"],
            synonyms_version=VERSION,
        ),
        catalog=catalog,
    )
    b = normalize_announcement_rule(
        rule(
            keywords=["A", "B"],
            topics=["asset_injection"],
            symbols=["BRK-B", "00700", "000958"],
            synonyms_version=VERSION,
        ),
        catalog=catalog,
    )
    assert a == b and a.sha256 == b.sha256
    assert a.selection.catalog_hash == catalog.sha256
    assert len(a.selection.alias_locks) == 1
    assert normalize_announcement_rule(a.to_dict(), catalog=catalog) == a
    projection = a.to_dict()
    projection["event"]["keywords"].append("changed")
    assert "changed" not in a.to_dict()["event"]["keywords"]
    with pytest.raises(FrozenInstanceError):
        a.canonical_json = "changed"
    for field in ("catalog_hash", "alias_locks", "expanded_terms"):
        forged = a.to_dict()
        forged["event"][field] = "forged"
        with pytest.raises(ValueError, match=f"stored_{field}_mismatch"):
            normalize_announcement_rule(forged, catalog=catalog)


def test_publication_version_and_alias_scope_are_not_widened():
    compiled = normalize_announcement_rule(
        rule(
            keywords=[],
            topics=["asset_injection"],
            synonyms_version=VERSION,
            symbols=["00700"],
        ),
        catalog=load_catalog(VERSION),
    ).selection
    a = match_announcement(compiled, market="A", title="发行股份购买资产")
    hk = match_announcement(compiled, market="HK", title="发行股份购买资产")
    assert a.matched and not hk.matched
    assert any("alias_not_applicable" in d for d in hk.diagnostics)
    with pytest.raises(ValueError, match="synonyms_version_mismatch"):
        normalize_announcement_rule(
            rule(synonyms_version=VERSION),
            catalog=load_catalog("asset-topics-2026-12-10-v1"),
        )


def test_literals_preserve_punctuation_boundaries_across_freezing():
    a = normalize_announcement_rule(rule(keywords=["资产，注入"]))
    b = normalize_announcement_rule(a.to_dict())
    assert a == b
    assert not match_announcement(b.selection, market="A", title="资产注入").matched
    assert match_announcement(b.selection, market="A", title="资产，注入").matched


def test_candidate_and_unknown_topic_diagnostics_survive():
    result = normalize_announcement_rule(
        rule(
            keywords=[],
            topics=["asset_injection", "新主题"],
            synonyms_version=VERSION,
        ),
        catalog=load_catalog(VERSION),
    )
    assert any(d.startswith("alias_not_enabled:") for d in result.diagnostics)
    assert "unknown_topic_no_expansion:新主题" in result.diagnostics


def test_legacy_normalization_bytes_match_pre_s1_snapshot():
    path = Path(__file__).parents[1] / "fixtures/announcements/s1_legacy_normalize.json"
    data = json.loads(path.read_text("utf-8"))
    assert data["baseline_commit"] == "1d87e519"
    for case in data["cases"]:
        actual = json.dumps(
            normalize_spec(case["input"]),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        assert actual == case["normalized_json"].encode("utf-8"), case["name"]
