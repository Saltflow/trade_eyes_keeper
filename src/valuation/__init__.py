"""Manual stock queries. Resource limits follow Pi/XBorder §6, Q16/Q24 (2026-12-13)."""

from datetime import timedelta

VERSION = "1.5.1"
MAX_SYMBOLS = 5
CONCURRENCY = 2
ADMISSION_SECONDS = 3
FOREGROUND_SECONDS = 10
TIMEOUT_SECONDS = 300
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
            "identity_ambiguous": "needs_clarification",
            "product_unsupported": "unsupported",
            "denied": "denied",
            "cancelled": "cancelled",
            "timeout": "timed_out",
        }.get(code, "failed")
