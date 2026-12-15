"""Pinned XBorder export-capabilities and host-owned immutable requests."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from uuid import uuid4

from jsonschema import Draft202012Validator, FormatChecker

from . import FUND_VERSION, PROFILE_VERSION, QUOTE_VERSION, SALES_VERSION, Rejected
from .identity import resolve

PROFILE = "xborder.profile/1"
EXPORT = "xborder.export/2"
MODEL_VERSION = "f4b0c06a44113ed7"
# Reviewed Git archives: original, HK_CLOSE, US_CLOSE and holding cash flows.
# Keep old snapshots readable. Never migrate a saved profile across revisions.
PROFILE_MODELS = {
    SALES_VERSION: ("8a22c11f3d9c4784",),  # XBorder v1.8.0, ac7f01b
    PROFILE_VERSION: (MODEL_VERSION,),
    QUOTE_VERSION: (
        "408b93cfd20e7317",
        "38afbafaef1a5da5",  # disclose the official share receipt budget
    ),  # 1.7.3 with dated growth inputs and raw closes
    FUND_VERSION: (
        "8a6f6e655d1ef04d",
        "823fd80c68fda2fc",
        "6abb74baff03a1d3",
        "9222c0baaacdbd7f",
    ),
}
KNOWN_MODELS = frozenset(m for models in PROFILE_MODELS.values() for m in models)
SCENARIOS = ("low", "base", "high")
FIELD = "realized_oil_price_usd_bbl"
HERE = Path(__file__).parent
PARAMETERS = json.loads((HERE / "valuation_assumption.json").read_bytes())
_INPUT = Draft202012Validator(PARAMETERS)
# XBorder 1.6.0 docs/export-profile-v2.md, 2026-12-13.
HASHES = {
    PROFILE: "9e0134c6a5028121c30f589ab351a076efea81541a4e06f877e8b9c2de8b47c9",
    EXPORT: "7114e3aeffdffc1c2cee7199dfd761d63767c4b25e76e887f29cef6fecc6af8f",
}


def digest(value: object) -> str:
    """Match workbench.digest: only integral floats change representation."""

    def canonical(obj):
        if isinstance(obj, float) and obj.is_integer():
            return int(obj)
        if isinstance(obj, dict):
            return {k: canonical(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [canonical(v) for v in obj]
        return obj

    data = json.dumps(
        canonical(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(data.encode()).hexdigest()


def _validator(name: str, file: str) -> Draft202012Validator:
    schema = json.loads((HERE.parents[1] / "docs/design" / file).read_bytes())
    if digest(schema) != HASHES[name]:
        raise RuntimeError(f"{name} schema digest mismatch")
    return Draft202012Validator(schema, format_checker=FormatChecker())


_REQUEST = _validator(PROFILE, "xborder_profile_v1.schema.json")
EXPORT_VALIDATOR = _validator(EXPORT, "xborder_export_v2.schema.json")


def verify_capabilities(caps: dict, version: str = PROFILE_VERSION) -> None:
    if caps.get("model_version") not in PROFILE_MODELS.get(version, ()):
        raise Rejected("profile_unsupported")
    expected = {
        "capability_version": 1,
        "producer_version": version,
        "profile_schema": PROFILE,
        "export_schema": EXPORT,
        "product": "stock",
        "model_profile": "oil_gas",
        "model_version": caps["model_version"],
        "field": FIELD,
        "unit": "USD/bbl",
        "scenarios": list(SCENARIOS),
        "mode": "absolute",
        "period": "explicit_forecast",
        "source": "user_explicit",
        "tail_policy": "model_default",
        "minimum": 0,
        "finite": True,
        "constraint_source": "oil_reserves.project_oil + xborder.profile/1",
        "schemas": {PROFILE: _REQUEST.schema, EXPORT: EXPORT_VALIDATOR.schema},
        "schema_sha256": HASHES,
    }
    if digest(caps) != digest(expected):
        raise Rejected("profile_unsupported")


def validate_profile(profile: dict, symbol: str) -> None:
    if not _REQUEST.is_valid(profile):
        raise Rejected("invalid_profile", "parse")
    if resolve(profile["symbol"])["symbol"] != symbol:
        raise Rejected("identity_mismatch")
    value = profile["overrides"][0]["value"]
    try:
        if not math.isfinite(value) or float(value) != value:
            raise Rejected("invalid_profile", "parse")
    except OverflowError:
        raise Rejected("invalid_profile", "parse") from None


def build_profile(args: dict) -> dict:
    error = next(_INPUT.iter_errors(args), None)
    if error:
        key = error.path[-1] if error.path else None
        code = {"unit": "unit_mismatch", "field": "driver_unsupported"}.get(key)
        raise Rejected(code or "invalid_profile", "parse")
    profile = {
        "schema": PROFILE,
        "symbol": args["symbol"],
        "product": "stock",
        "model_profile": "oil_gas",
        "overrides": [
            dict(
                args["overrides"][0],
                mode="absolute",
                source="user_explicit",
                scenarios=list(SCENARIOS),
            )
        ],
        "tail_policy": "model_default",
    }
    validate_profile(profile, resolve(args["symbol"])["symbol"])
    return profile


class Profiles:
    def __init__(self, store):
        self.store = store
        with store.connection() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS valuation_profiles(
                  id TEXT PRIMARY KEY, scope TEXT NOT NULL, message TEXT NOT NULL,
                  request_id TEXT NOT NULL, original_text TEXT NOT NULL, op TEXT NOT NULL,
                  body TEXT NOT NULL, hash TEXT NOT NULL, capability_version INTEGER NOT NULL,
                  model_version TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  UNIQUE(scope,message))""")

    def save(
        self,
        scope: str,
        message: str,
        request_id: str,
        text: str,
        op: str,
        profile: dict,
        model_version: str = MODEL_VERSION,
    ) -> dict:
        if model_version not in KNOWN_MODELS:
            raise Rejected("profile_unsupported")
        body = json.dumps(profile, ensure_ascii=False, allow_nan=False)
        with self.store.connection() as db:
            db.execute(
                """
                INSERT INTO valuation_profiles
                (id,scope,message,request_id,original_text,op,body,hash,capability_version,model_version)
                VALUES (?,?,?,?,?,?,?,?,1,?) ON CONFLICT(scope,message) DO NOTHING""",
                (
                    uuid4().hex,
                    scope,
                    message,
                    request_id,
                    text,
                    op,
                    body,
                    digest(profile),
                    model_version,
                ),
            )
            row = db.execute(
                "SELECT * FROM valuation_profiles WHERE scope=? AND message=?",
                (scope, message),
            ).fetchone()
            if (
                row["hash"] != digest(profile)
                or row["original_text"] != text
                or row["model_version"] != model_version
                or row["op"] != op
            ):
                raise Rejected("profile_mismatch")
            return self._read(row)

    def load(self, scope: str, key: str, *, prepared: bool = False) -> dict:
        with self.store.connection() as db:
            row = db.execute(
                "SELECT * FROM valuation_profiles WHERE scope=? AND id=?", (scope, key)
            ).fetchone()
        if not row or row["op"] != ("prepare_profile" if prepared else "evaluate"):
            raise Rejected("profile_mismatch")
        return self._read(row)

    @staticmethod
    def _read(row) -> dict:
        profile = json.loads(row["body"])
        identity = resolve(profile["symbol"])
        validate_profile(profile, identity["symbol"])
        if (
            digest(profile) != row["hash"]
            or row["model_version"] not in KNOWN_MODELS
            or row["capability_version"] != 1
        ):
            raise Rejected("profile_mismatch")
        return {
            "profile_id": row["id"],
            "profile_hash": row["hash"],
            "identity": identity,
            "overrides": profile["overrides"],
            "capability_version": row["capability_version"],
            "model_id": profile["model_profile"],
            "model_version": row["model_version"],
            "requested": profile,
        }
