"""Reference accounts read only the accounting fields of deployed profiles.

Keep the existing YAML locations and profile identities so historical receipts,
fixed FX conversions and in-kind estimates remain verifiable without a strategy.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path

import yaml

from .config_store import DEFAULT_CONFIG_PATH as DEFAULT_APPLICATION_PATH

DEFAULT_PATH = DEFAULT_APPLICATION_PATH.with_name("optimizer_constraints.yaml")
MARKET_GROUPS = ("a_share", "hk", "us")


def stable_hash(value: object) -> str:
    """Preserve the original serialization of corporate action evidence."""
    payload = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class ReferenceProfile:
    execution_profile: str
    initial_capital: float
    commission_rate: float
    lot_sizes: dict[str, int]
    fx_rates: dict[str, float]
    withholding_rates: dict[str, float]


def _read(path: Path) -> dict:
    try:
        values = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"unable to load configuration {path}") from exc
    if not isinstance(values, dict):
        raise ValueError(f"configuration root must be a mapping: {path}")  # noqa: TRY004
    return values


def _number(value: object) -> float:
    if isinstance(value, bool) or not math.isfinite(float(value)):
        raise ValueError("account inputs must be finite numbers")
    return float(value)


def _resolve(group: str, app: dict, registry: dict) -> ReferenceProfile:
    if group not in MARKET_GROUPS:
        raise ValueError(f"unknown reference market: {group}")
    try:
        name = app["optimizer"]["markets"][group]["execution_profile"]
        raw = registry["execution_profiles"][name]
        capital = _number(raw["initial_capital"])
        commission = _number(raw["commission_rate"])
        lot = _number(raw["lot_sizes"][group])
        fx = {key: _number(value) for key, value in raw["fx_rates"].items()}
        withholding = _number(raw["withholding_rates"][group])
        if not isinstance(name, str) or not name.strip():
            raise ValueError("missing execution_profile")
        if capital <= 0 or commission < 0 or not 0 <= withholding < 1:
            raise ValueError("invalid capital, commission or withholding")
        if lot <= 0 or not lot.is_integer():
            raise ValueError("lot size must be a positive integer")
        if group not in fx or any(rate <= 0 for rate in fx.values()):
            raise ValueError("missing or invalid currency conversion")
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise ValueError(f"{group}: invalid reference profile ({exc})") from exc
    return ReferenceProfile(
        execution_profile=name,
        initial_capital=capital,
        commission_rate=commission,
        lot_sizes={group: int(lot)},
        fx_rates=fx,
        withholding_rates={group: withholding},
    )


def load_reference_profile(
    group: str,
    application_config: dict | Path | str | None = None,
    constraints_path: Path | str | None = None,
) -> ReferenceProfile:
    app = (
        application_config
        if isinstance(application_config, dict)
        else _read(Path(application_config or DEFAULT_APPLICATION_PATH))
    )
    return _resolve(group, app, _read(Path(constraints_path or DEFAULT_PATH)))


def load_reference_profiles(
    config: dict, groups: tuple[str, ...] = MARKET_GROUPS
) -> dict[str, ReferenceProfile]:
    registry = _read(DEFAULT_PATH)
    return {group: _resolve(group, config, registry) for group in groups}
