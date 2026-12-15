"""Manual valuation queries. Resource limits follow Pi/XBorder §6, Q16/Q24 (2026-12-13)."""

from datetime import timedelta

VERSION = "1.5.1"
PROFILE_VERSION = "1.6.0"
REFERENCE_VERSION = "1.7.1"
FUND_VERSION = "1.7.2"
QUOTE_VERSION = "1.7.3"
SALES_VERSION = "1.8.0"
QUOTE_VERSIONS = (QUOTE_VERSION, SALES_VERSION)
FUND_VERSIONS = (FUND_VERSION, *QUOTE_VERSIONS)
EXPORT_VERSIONS = (VERSION, PROFILE_VERSION, REFERENCE_VERSION, *FUND_VERSIONS)
MAX_SYMBOLS = 5
CONCURRENCY = 2
ADMISSION_SECONDS = 3
FOREGROUND_SECONDS = 10
# Allow slow source retries in the background. The foreground wait stays at 10s.
TIMEOUT_SECONDS = 600
REUSE = timedelta(hours=24)


class Rejected(ValueError):
    """Only stable, host-defined codes and safe diagnostics cross into Pi."""

    def __init__(self, code: str, stage: str = "validation", message: str = ""):
        super().__init__(code)
        self.error = {
            "code": code,
            "stage": stage,
            "message": message or code,
            "retryable": code
            in {
                "admission_busy",
                "timeout",
                "engine_unavailable",
                "calculation_error",
                "stale_source",
            },
        }
        self.state = {
            "assumption_ambiguous": "needs_clarification",
            "reference_rate_mismatch": "needs_clarification",
            "reference_rate_unsupported": "unsupported",
            "profile_unsupported": "unsupported",
            "driver_unsupported": "unsupported",
            "identity_ambiguous": "needs_clarification",
            "product_unsupported": "unsupported",
            "not_valued": "unsupported",
            "fund_trigger_unsupported": "unsupported",
            "fund_rate_unsupported": "unsupported",
            "denied": "denied",
            "cancelled": "cancelled",
            "timeout": "timed_out",
        }.get(code, "failed")
