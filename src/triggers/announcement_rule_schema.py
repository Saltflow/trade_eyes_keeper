"""S1 offline announcement contract; deliberately not wired into models/store.

Design 3.4/9.1 (2026-12-10). Published alias catalogs are explicit inputs:
loading them is the caller's responsibility. The immutable JSON projection is
for future persistence/preview, not permission to execute a rule.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass

from .announcement_keywords import (
    NORMALIZATION_VERSION,
    AliasCatalog,
    KeywordSelection,
    compile_selection,
)

KIND = "announcement.classified"
POLICY_VERSION = "announcement_v1"
# Design 7.4/9.1: fixed seven-day series policy, configurable including zero.
DEFAULT_SERIES_COOLDOWN_SECONDS = 7 * 24 * 60 * 60
MAX_DAY_OFFSET = 365  # Existing event technical boundary, design 9.1.


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise ValueError(code)


def _encode(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def canonical_symbol(value: str) -> str:
    """Normalize spelling only; neither existence nor security type is inferred."""
    _require(isinstance(value, str), "symbol_must_be_string")
    value = value.strip().upper()
    _require(bool(re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,63}", value)), "invalid_symbol")
    if value.endswith((".SI", "-SI")):
        return value[:-3] + ".SI"
    if value.endswith(".HK") and value[:-3].isdigit():
        value = value[:-3]
    if value.isdigit() and len(value) <= 5:
        return value.zfill(5)
    return value.replace(".", "-")


def _strings(value: object, field: str) -> list[str]:
    _require(isinstance(value, list), f"{field}_must_be_list")
    _require(
        all(isinstance(s, str) and s.strip() for s in value),
        f"{field}_requires_nonempty_strings",
    )
    return sorted({s.strip() for s in value})


def _clock(value: object) -> str:
    _require(
        isinstance(value, str)
        and bool(re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value)),
        "time_must_be_HH_MM",
    )
    return value


@dataclass(frozen=True)
class AnnouncementRuleSpec:
    canonical_json: str
    selection: KeywordSelection
    diagnostics: tuple[str, ...]

    def to_dict(self) -> dict:
        """Return an isolated mutable projection, never the stored definition."""
        return json.loads(self.canonical_json)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.canonical_json.encode("utf-8")).hexdigest()

    @property
    def symbols(self) -> tuple[str, ...] | None:
        values = self.to_dict()["event"].get("symbols")
        return tuple(values) if values is not None else None


def normalize_announcement_rule(
    spec: dict,
    *,
    catalog: AliasCatalog | None = None,
) -> AnnouncementRuleSpec:
    """Validate keyword-only S1 input, or verify/rebuild its frozen projection.

    Does not dispatch legacy rules or change their normalizer. A catalog must
    have been validated by P1a load_catalog; there is no latest-version lookup.
    Unknown identities and per-market alias/field limitations are handled by
    the separate dependency preview, not by silently widening this selector.
    """
    _require(isinstance(spec, dict), "rule_must_be_object")
    _require(
        not set(spec) - {"label", "event", "actions", "match_policy"},
        "unsupported_announcement_rule_fields",
    )
    # Check finite JSON and detach caller-owned mutable inputs.
    spec = json.loads(_encode(spec))
    event = spec.get("event")
    _require(isinstance(event, dict), "event_required")
    _require(event.get("kind") == KIND, "announcement_classified_required")
    _require(
        event.get("policy_version") == POLICY_VERSION,
        "announcement_policy_version_required",
    )
    if event.get("selection") in {"category", "both", "subtypes", "all"}:
        raise ValueError("category_classifier_not_enabled")
    _require(event.get("selection") == "keyword", "selection_keyword_required")
    allowed = {
        "kind",
        "policy_version",
        "selection",
        "topics",
        "keywords",
        "synonyms_version",
        "normalization_version",
        "keyword_fields",
        "categories",
        "symbols",
        "include_routine",
        "include_unknown",
        "exclude_ah_overseas",
        "series_cooldown_seconds",
        "timezone",
        "day_offsets",
        "notify_at",
        "offset_times",
        "report_period",
        "catalog_hash",
        "alias_locks",
        "expanded_terms",
    }
    _require(not set(event) - allowed, "unsupported_announcement_event_fields")
    _require(event.get("categories", []) == [], "category_classifier_not_enabled")
    _require(
        event.get("normalization_version") == NORMALIZATION_VERSION,
        "normalization_version_mismatch",
    )
    version = event.get("synonyms_version")
    _require(isinstance(version, str) and bool(version), "synonyms_version_required")
    keywords = _strings(event.get("keywords", []), "keywords")
    topics = _strings(event.get("topics", []), "topics")
    # Validate original phrases first: normalization must not hide wildcards.
    compile_selection(
        keywords=keywords, topics=topics, synonyms_version=version, catalog=catalog
    )
    # P1a match text is not a new literal: punctuation becomes a boundary space
    # which a second pass could remove between Han characters. Keep literals.
    names = {label: key for key, label in catalog.topics} if catalog else {}
    ids = {key for key, _ in catalog.topics} if catalog else set()
    topics = sorted({word if word in ids else names.get(word, word) for word in topics})
    compiled = compile_selection(
        keywords=keywords, topics=topics, synonyms_version=version, catalog=catalog
    )
    fields = _strings(event.get("keyword_fields", ["title"]), "keyword_fields")
    _require(
        bool(fields) and set(fields) <= {"title", "primaryDocDescription"},
        "unsupported_keyword_fields",
    )
    normalized = {
        "kind": KIND,
        "policy_version": POLICY_VERSION,
        "selection": "keyword",
        "topics": topics,
        "keywords": keywords,
        "synonyms_version": version,
        "normalization_version": NORMALIZATION_VERSION,
        "keyword_fields": fields,
        "categories": [],
        "catalog_hash": compiled.catalog_hash,
        "alias_locks": [list(lock) for lock in compiled.alias_locks],
        "expanded_terms": [asdict(term) for term in compiled.terms],
    }
    # Canonical JSON converts tuple scopes to lists, including round trips.
    normalized = json.loads(_encode(normalized))
    for field in ("catalog_hash", "alias_locks", "expanded_terms"):
        if field in event:
            _require(event[field] == normalized[field], f"stored_{field}_mismatch")
    for field, default in (
        ("include_routine", False),
        ("include_unknown", False),
        ("exclude_ah_overseas", True),
    ):
        value = event.get(field, default)
        _require(type(value) is bool, f"{field}_must_be_boolean")
        normalized[field] = value
    cooldown = event.get("series_cooldown_seconds", DEFAULT_SERIES_COOLDOWN_SECONDS)
    _require(type(cooldown) is int and cooldown >= 0, "invalid_series_cooldown")
    normalized["series_cooldown_seconds"] = cooldown
    _require(
        event.get("timezone", "Asia/Shanghai") == "Asia/Shanghai",
        "timezone_must_be_Asia_Shanghai",
    )
    normalized["timezone"] = "Asia/Shanghai"
    offsets = event.get("day_offsets", [0])
    _require(
        isinstance(offsets, list)
        and bool(offsets)
        and all(type(n) is int and 0 <= n <= MAX_DAY_OFFSET for n in offsets),
        "invalid_day_offsets",
    )
    normalized["day_offsets"] = sorted(set(offsets))
    overrides = event.get("offset_times", {})
    _require(isinstance(overrides, dict), "invalid_offset_times")
    normalized["offset_times"] = {}
    for key, value in overrides.items():
        _require(
            bool(re.fullmatch(r"0|[1-9]\d*", key)) and int(key) in offsets,
            "invalid_offset_time_key",
        )
        normalized["offset_times"][key] = _clock(value)
    if "notify_at" in event:
        normalized["notify_at"] = _clock(event["notify_at"])
    if "symbols" in event:
        symbols = _strings(event["symbols"], "symbols")
        _require(bool(symbols), "empty_symbols_not_allowed")
        normalized["symbols"] = sorted({canonical_symbol(s) for s in symbols})
    if "report_period" in event:
        period = event["report_period"]
        _require(
            isinstance(period, str) and 1 <= len(period.strip()) <= 64,
            "invalid_report_period",
        )
        normalized["report_period"] = period.strip()
    label = spec.get("label", "公告触发器")
    _require(
        isinstance(label, str) and 1 <= len(label.strip()) <= 200, "invalid_rule_label"
    )
    policy = spec.get("match_policy", "edge")
    _require(policy in {"edge", "once", "level"}, "invalid_match_policy")
    actions = spec.get("actions", [{"kind": "daily"}])
    _require(isinstance(actions, list) and 1 <= len(actions) <= 16, "invalid_actions")
    normalized_actions = []
    for action in actions:
        _require(
            isinstance(action, dict) and not set(action) - {"kind", "payload"},
            "invalid_action_fields",
        )
        _require(
            action.get("kind") in {"daily", "brief"}, "action_must_be_daily_or_brief"
        )
        payload = action.get("payload", {})
        _require(isinstance(payload, dict), "action_payload_must_be_object")
        normalized_actions.append({"kind": action["kind"], "payload": payload})
    actions_by_json = {_encode(action): action for action in normalized_actions}
    diagnostics = list(compiled.diagnostics)
    if normalized["include_unknown"]:
        diagnostics.append("include_unknown_does_not_bypass_keyword_match")
    if normalized.get("symbols") is None:
        diagnostics.append("dynamic_monitored_pool:resolve_at_slot")
        diagnostics.append("dynamic_monitored_pool:unconfirmed_members_require_preview")
    return AnnouncementRuleSpec(
        _encode(
            {
                "label": label.strip(),
                "event": normalized,
                "match_policy": policy,
                "actions": [actions_by_json[key] for key in sorted(actions_by_json)],
            }
        ),
        compiled,
        tuple(sorted(set(diagnostics))),
    )
