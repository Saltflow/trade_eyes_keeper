"""Read previously generated instrument profiles for daily reports."""

import logging
from pathlib import Path

from .models import InstrumentAuditReport

logger = logging.getLogger(__name__)


def load_latest_audit(
    output_dir: str | Path = "data/instrument_audit",
) -> InstrumentAuditReport | None:
    path = Path(output_dir) / "latest.json"
    if not path.exists():
        return None
    try:
        return InstrumentAuditReport.parse_raw(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Unable to load latest instrument audit: %s", exc)
        return None
