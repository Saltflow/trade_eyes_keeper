"""Pure title matching; no trigger, provider, report or network integration.

Policy: design.md 3.4 / 4.0, user decision 2026-12-10. Topic aliases are
versioned data, never inferred. Callers explicitly load a version, compile a
selection, then reuse that immutable selection. No default/latest version.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence

DATA_DIR = Path(__file__).with_name("data") / "announcement_keywords"
NORMALIZATION_VERSION = f"nfkc-ucd-{unicodedata.unidata_version}-opencc-1.1.9-char-v1"
MARKETS = frozenset({"A", "HK", "SGX", "US"})
# Literal phrases only. Parentheses/dots remain literal punctuation, not regex.
PATTERN_OPERATORS = frozenset("*?[]{}|^$\\")
# SEC document labels are not substantive descriptions. No FORM_LABELS import.
GENERIC_US_DESCRIPTIONS = frozenset(
    {
        "current report",
        "quarterly report",
        "annual report",
        "form",
        "report",
        "重大事件报告",
        "重大事项报告",
        "季度报告",
        "年度报告",
        "临时报告",
        "境外发行人报告",
        "基金年度股东报告",
        "基金半年度股东报告",
        "基金投资组合披露",
        "基金招募说明书补充",
        "基金注册文件更新",
        "股东大会委托书",
    }
)
GENERIC_US_FORMS = frozenset(
    {
        "8 k",
        "8 k a",
        "10 q",
        "10 q a",
        "10 k",
        "10 k a",
        "6 k",
        "20 f",
        "40 f",
        "4",
        "13g",
        "13d",
        "144",
        "nport p",
        "13f hr",
        "n csr",
        "n csrs",
        "497",
        "485bpos",
        "def 14a",
    }
)
# Lexical evidence, not a category classifier or a claim about economic outcome.
STAGE_PHRASES = (
    ("解除限售", "unlock_follow_up", "解禁后续/后续进展"),
    ("发行结果", "issuance_results", "发行结果"),
    ("终止", "termination_mentioned", "标题提及终止"),
    ("取消", "cancellation_mentioned", "标题提及取消"),
    ("撤回", "withdrawal_mentioned", "标题提及撤回"),
    ("更正", "correction_mentioned", "标题提及更正"),
)


@dataclass(frozen=True)
class NormalizedText:
    raw: str
    text: str
    spans: tuple[tuple[int, int], ...]
    diagnostics: tuple[str, ...]
    version: str = NORMALIZATION_VERSION


@dataclass(frozen=True)
class Alias:
    alias_id: str
    topic_id: str
    canonical: str
    alias: str
    status: str
    markets: tuple[str, ...]
    fields: tuple[str, ...]
    sha256: str


@dataclass(frozen=True)
class AliasCatalog:
    version: str
    sha256: str
    topics: tuple[tuple[str, str], ...]
    aliases: tuple[Alias, ...]


@dataclass(frozen=True)
class Term:
    keyword: str
    phrase: str
    alias_id: str | None = None
    alias_hash: str | None = None
    markets: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class KeywordSelection:
    terms: tuple[Term, ...]
    synonyms_version: str
    catalog_hash: str | None
    alias_locks: tuple[tuple[str, str], ...]
    diagnostics: tuple[str, ...]
    normalization_version: str = NORMALIZATION_VERSION


@dataclass(frozen=True)
class MatchEvidence:
    keyword: str
    phrase: str
    alias_id: str | None
    alias_hash: str | None
    field: str
    raw_start: int
    raw_end: int
    raw_fragment: str


@dataclass(frozen=True)
class StageHint:
    code: str
    label: str
    field: str
    raw_start: int
    raw_end: int
    raw_fragment: str


@dataclass(frozen=True)
class MatchResult:
    matched: bool
    field_available: bool
    matched_keywords: tuple[str, ...]
    matched_alias_ids: tuple[str, ...]
    evidence: tuple[MatchEvidence, ...]
    stage_hints: tuple[StageHint, ...]
    field: str
    raw_text: str
    selected_text: str
    normalization_version: str
    synonyms_version: str
    catalog_hash: str | None
    alias_locks: tuple[tuple[str, str], ...]
    diagnostics: tuple[str, ...]


def content_hash(value: Mapping[str, Any]) -> str:
    """Canonical UTF-8 JSON SHA256, excluding only this object's sha256 field."""
    payload = {k: v for k, v in value.items() if k != "sha256"}
    raw = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@lru_cache(maxsize=1)
def _traditional_mapping() -> dict[str, tuple[str, ...]]:
    manifest = json.loads((DATA_DIR / "normalization_manifest.json").read_text("utf-8"))
    expected = next(x for x in manifest["files"] if x["file"] == "TSCharacters.txt")
    raw = (DATA_DIR / "TSCharacters.txt").read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected["sha256"]:
        raise ValueError("normalization_data_hash_mismatch")
    mapping = {}
    for line in raw.decode("utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        source, targets = line.split("\t")
        mapping[source] = tuple(targets.split())
    return mapping


def _han(char: str) -> bool:
    return unicodedata.name(char, "").startswith("CJK UNIFIED IDEOGRAPH")


def normalize_text(raw: str) -> NormalizedText:
    """NFKC/casefold with Python code-point offsets into the untouched input.

    Re-normalizing prefixes preserves offsets for compositions (including
    combining marks and Hangul) and expansions (ligatures, fullwidth, sharp S).
    Titles are short; this deliberately favors exact provenance over shortcuts.
    OpenCC's first character alternative is fixed, ambiguities are surfaced;
    this is not OpenCC's context-sensitive phrase engine.
    """
    if not isinstance(raw, str):
        raise TypeError("text_must_be_string")
    previous = ""
    spans: list[tuple[int, int]] = []
    for end in range(1, len(raw) + 1):
        current = unicodedata.normalize("NFKC", raw[:end]).casefold()
        common = 0
        while (
            common < len(previous)
            and common < len(current)
            and previous[common] == current[common]
        ):
            common += 1
        start = spans[common][0] if common < len(spans) else end - 1
        spans[common:] = [(start, end)] * (len(current) - common)
        previous = current
    mapping = _traditional_mapping()
    chars: list[tuple[str, tuple[int, int], bool]] = []
    diagnostics = []
    for char, span in zip(previous, spans):
        choices = mapping.get(char, (char,))
        if len(choices) > 1:
            diagnostics.append(f"traditional_ambiguity:{char}:{'/'.join(choices)}")
        for converted in choices[0]:
            punctuation = unicodedata.category(converted).startswith("P")
            if punctuation or converted.isspace():
                chars.append((" ", span, punctuation))
            else:
                chars.append((converted, span, False))
    output: list[str] = []
    output_spans: list[tuple[int, int]] = []
    i = 0
    while i < len(chars):
        char, span, _ = chars[i]
        if char != " ":
            output.append(char)
            output_spans.append(span)
            i += 1
            continue
        end = i + 1
        while end < len(chars) and chars[end][0] == " ":
            end += 1
        has_punctuation = any(row[2] for row in chars[i:end])
        han_layout = (
            i > 0
            and end < len(chars)
            and _han(chars[i - 1][0])
            and _han(chars[end][0])
            and not has_punctuation
        )
        if not han_layout and output and end < len(chars):
            output.append(" ")
            output_spans.append((span[0], chars[end - 1][1][1]))
        i = end
    return NormalizedText(
        raw, "".join(output), tuple(output_spans), tuple(dict.fromkeys(diagnostics))
    )


def load_catalog(version: str, path: Path | None = None) -> AliasCatalog:
    """Explicit local data load; validate immutable version and per-alias hashes."""
    payload = json.loads(
        (path or DATA_DIR / "aliases.json").read_text(encoding="utf-8")
    )
    versions = [v for v in payload["versions"] if v["version"] == version]
    if len(versions) != 1:
        raise ValueError("unknown_or_duplicate_synonyms_version")
    value = versions[0]
    if content_hash(value) != value["sha256"]:
        raise ValueError("catalog_hash_mismatch")
    aliases = []
    seen = set()
    topics = value["topics"]
    for row in value["aliases"]:
        if row["alias_id"] in seen or row["topic_id"] not in topics:
            raise ValueError("invalid_alias_identity")
        seen.add(row["alias_id"])
        if row["version"] != version or content_hash(row) != row["sha256"]:
            raise ValueError("alias_hash_or_version_mismatch")
        if row["status"] not in {"candidate", "approved", "disabled"}:
            raise ValueError("invalid_alias_status")
        if row["canonical"] != topics[row["topic_id"]]:
            raise ValueError("alias_canonical_mismatch")
        if not row["markets"] or not set(row["markets"]) <= MARKETS:
            raise ValueError("invalid_alias_markets")
        if not row["fields"] or not set(row["fields"]) <= {
            "title",
            "primaryDocDescription",
        }:
            raise ValueError("invalid_alias_fields")
        if row["status"] == "approved" and not all(
            row.get(key)
            for key in (
                "evidence_sources",
                "positive_ids",
                "negative_ids",
                "approval",
                "relation_type",
            )
        ):
            raise ValueError("approved_alias_missing_evidence")
        aliases.append(
            Alias(
                row["alias_id"],
                row["topic_id"],
                row["canonical"],
                row["alias"],
                row["status"],
                tuple(row["markets"]),
                tuple(row["fields"]),
                row["sha256"],
            )
        )
    return AliasCatalog(version, value["sha256"], tuple(topics.items()), tuple(aliases))


def _literal(phrase: str) -> str:
    if not isinstance(phrase, str):
        raise TypeError("literal_phrase_must_be_string")
    if any(c in PATTERN_OPERATORS for c in unicodedata.normalize("NFKC", phrase)):
        raise ValueError("regex_and_wildcards_not_supported")
    if not normalize_text(phrase).text:
        raise ValueError("empty_literal_phrase")
    return phrase


def compile_selection(
    *,
    keywords: Sequence[str] = (),
    topics: Sequence[str] = (),
    synonyms_version: str,
    catalog: AliasCatalog | None = None,
    expected_catalog_hash: str | None = None,
    expected_alias_locks: Sequence[tuple[str, str]] | None = None,
) -> KeywordSelection:
    """Compile topic OR literal phrases; freeze automatic expansion and locks.

    Unknown topics are literal user text with a diagnostic, never inferred IDs.
    Pass stored expected hashes when reconstructing an existing selection.
    """
    if isinstance(keywords, str) or isinstance(topics, str):
        raise TypeError("phrase_lists_required")
    if not keywords and not topics:
        raise ValueError("at_least_one_keyword_or_topic_required")
    if synonyms_version == "literal-only":
        if catalog is not None:
            raise ValueError("literal_only_does_not_accept_catalog")
    elif catalog is None or catalog.version != synonyms_version:
        raise ValueError("synonyms_version_mismatch")
    topic_names = dict(catalog.topics) if catalog else {}
    terms = [Term(_literal(word), word) for word in keywords]
    diagnostics = []
    for topic in topics:
        _literal(topic)
        topic_id = (
            topic
            if topic in topic_names
            else next(
                (key for key, label in topic_names.items() if label == topic), None
            )
        )
        canonical = topic_names[topic_id] if topic_id else topic
        terms.append(Term(canonical, canonical))
        if topic_id is None:
            diagnostics.append(f"unknown_topic_no_expansion:{topic}")
            continue
        for alias in catalog.aliases:
            if alias.topic_id != topic_id:
                continue
            if alias.status != "approved":
                diagnostics.append(
                    f"alias_not_enabled:{alias.alias_id}:{alias.status}:recall_gap"
                )
                continue
            _literal(alias.alias)
            terms.append(
                Term(
                    canonical,
                    alias.alias,
                    alias.alias_id,
                    alias.sha256,
                    alias.markets,
                    alias.fields,
                )
            )
    terms = tuple(dict.fromkeys(terms))
    locks = tuple(sorted({(t.alias_id, t.alias_hash) for t in terms if t.alias_id}))
    catalog_hash = catalog.sha256 if catalog else None
    if expected_catalog_hash is not None and expected_catalog_hash != catalog_hash:
        raise ValueError("stored_catalog_hash_mismatch")
    if (
        expected_alias_locks is not None
        and tuple(sorted(expected_alias_locks)) != locks
    ):
        raise ValueError("stored_alias_locks_mismatch")
    return KeywordSelection(
        terms,
        synonyms_version,
        catalog_hash,
        locks,
        tuple(dict.fromkeys(diagnostics)),
    )


def _field(
    market: str,
    title: str | None,
    category: str | None,
    primary_doc_description: str | None,
    field: str,
    form: str | None,
) -> tuple[str, int, bool, tuple[str, ...]]:
    if market not in MARKETS:
        raise ValueError("unsupported_market")
    if market == "US":
        if field != "primaryDocDescription" or not primary_doc_description:
            return title or "", 0, False, ("field_unavailable:us_description_required",)
        raw = primary_doc_description
        normalized = normalize_text(raw).text
        normalized_form = normalize_text(form or "").text
        # A genuine description must be passed explicitly, not synthesized here.
        remainder = normalized
        forms = {normalized_form} if normalized_form else GENERIC_US_FORMS
        for form_label in sorted(forms, key=len, reverse=True):
            for prefix in (f"form {form_label}", form_label):
                if remainder == prefix or remainder.startswith(prefix + " "):
                    remainder = remainder[len(prefix) :].strip()
                    break
            if remainder != normalized:
                break
        if not remainder or remainder in GENERIC_US_DESCRIPTIONS:
            return raw, 0, False, ("field_unavailable:generic_us_description",)
        # Common form-only descriptions are rejected even without a form argument.
        if remainder.removeprefix("form ") in GENERIC_US_FORMS:
            return raw, 0, False, ("field_unavailable:form_only_description",)
        return raw, 0, True, ()
    if field != "title":
        raise ValueError("market_requires_title")
    raw = title or ""
    if not normalize_text(raw).text:
        return raw, 0, False, ("field_unavailable:empty_title",)
    if market == "SGX" and "::" in raw:
        prefix, substantive = raw.split("::", 1)
        if (
            category
            and normalize_text(prefix).text == normalize_text(category).text
            and normalize_text(substantive).text
            and "::" not in substantive
        ):
            return raw, len(prefix) + 2, True, ()
        return raw, 0, True, ("sgx_unknown_prefix_structure:original_title_retained",)
    return raw, 0, True, ()


def _occurrences(text: NormalizedText, phrase: str):
    needle = normalize_text(phrase).text
    start = text.text.find(needle)
    while start >= 0:
        yield text.spans[start][0], text.spans[start + len(needle) - 1][1]
        start = text.text.find(needle, start + 1)


def match_announcement(
    selection: KeywordSelection,
    *,
    market: str,
    title: str | None = None,
    category: str | None = None,
    primary_doc_description: str | None = None,
    field: str = "title",
    form: str | None = None,
) -> MatchResult:
    """Match an explicit field only; no fetching, category inference or sending."""
    if selection.normalization_version != NORMALIZATION_VERSION:
        raise ValueError("normalization_version_mismatch")
    raw, offset, available, diagnostics = _field(
        market, title, category, primary_doc_description, field, form
    )
    selected = raw[offset:] if available else ""
    normalized = normalize_text(selected)
    diagnostics = list(selection.diagnostics + diagnostics + normalized.diagnostics)
    evidence = []
    hints = []
    if available:
        for term in selection.terms:
            if term.alias_id and (
                market not in term.markets or field not in term.fields
            ):
                diagnostics.append(
                    f"alias_not_applicable:{term.alias_id}:{market}:{field}"
                )
                continue
            diagnostics.extend(normalize_text(term.phrase).diagnostics)
            for start, end in _occurrences(normalized, term.phrase):
                start, end = start + offset, end + offset
                evidence.append(
                    MatchEvidence(
                        term.keyword,
                        term.phrase,
                        term.alias_id,
                        term.alias_hash,
                        field,
                        start,
                        end,
                        raw[start:end],
                    )
                )
        if evidence:
            for phrase, code, label in STAGE_PHRASES:
                for start, end in _occurrences(normalized, phrase):
                    start, end = start + offset, end + offset
                    hints.append(
                        StageHint(code, label, field, start, end, raw[start:end])
                    )
    return MatchResult(
        bool(evidence),
        available,
        tuple(dict.fromkeys(e.keyword for e in evidence)),
        tuple(dict.fromkeys(e.alias_id for e in evidence if e.alias_id)),
        tuple(evidence),
        tuple(hints),
        field,
        raw,
        selected,
        NORMALIZATION_VERSION,
        selection.synonyms_version,
        selection.catalog_hash,
        selection.alias_locks,
        tuple(dict.fromkeys(diagnostics)),
    )
