"""Check request, identity and override receipts. XBorder owns financial arithmetic."""

from __future__ import annotations

from math import isclose

from . import Rejected, has_identifier
from .profiles import SCENARIOS, digest

# Relative representation tolerance for a unit conversion in the receipt.
PRICE_RTOL = 1e-14


def _check(condition):
    if not condition:
        raise Rejected("override_not_applied")


def verify_audit(profile: dict, receipt: dict, env: dict, raw: dict) -> None:
    audit = env["profile_audit"]
    _check(digest(audit) == digest(raw["profile_audit"]))
    _check(
        digest(profile)
        == digest(audit["requested"])
        == audit["profile_hash"]
        == receipt["profile_hash"]
    )
    _check(all(w in receipt["warnings"] for w in audit["warnings"]))
    _check(
        has_identifier(audit["model_version"])
        and audit["model_version"] == env["stock"]["model_version"]
    )
    _check(bool(raw["valuations"]) == (raw["valuation_basis"] != "unavailable"))
    requested = profile["overrides"][0]
    entries = audit["effective_overrides"]
    years = raw["forecast_years"]
    _check(years > 0 and len(entries) == len(SCENARIOS) * years)
    seen = set()
    for e in entries:
        # The contract permits round-off when converting an absolute override to model units.
        _check(
            e["field"] == requested["field"]
            and e["unit"] == requested["unit"]
            and e["period"] == requested["period"]
            and e["scenario"] in SCENARIOS
            and e["requested_value"] == requested["value"]
            and isclose(e["effective_value"], requested["value"], rel_tol=PRICE_RTOL)
            and e["period_start"] <= e["period_end"]
            and e["anchor_source"].strip()
            and e["raw_ref"] not in seen
        )
        if "envelope_sha256" not in receipt:
            # Legacy v2 receipts had no package digest. Bind each reference to its row.
            sc = e["scenario"]
            bridge = raw["driver_model"]["projections"][sc]["bridge"]
            i = int(e["raw_ref"].rsplit("/", 1)[1])
            _check(
                0 <= i < years
                and e["raw_ref"]
                == f"/driver_model/projections/{sc}/bridge/operating_path/{i}"
                and len(bridge["parameter_path"])
                == len(bridge["operating_path"])
                == years
                and bridge["parameter_path"][i]["price_factor"]
                == e["conversion_factor"]
                and bridge["operating_path"][i]["price"] == e["effective_value"]
            )
        seen.add(e["raw_ref"])
    periods = [
        [(e["period_start"], e["period_end"]) for e in entries if e["scenario"] == sc]
        for sc in SCENARIOS
    ]
    _check(
        all(
            len(p) == years and p == periods[0] and len(set(p)) == years
            for p in periods
        )
    )
