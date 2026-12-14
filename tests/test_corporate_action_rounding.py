from datetime import date

import pytest

from src.data.corporate_action_schedule import build_corporate_action_schedule
from src.data.market_history import CorporateAction


def test_rounding_survives_schedule_slicing_currency_and_tax():
    action = CorporateAction(
        code="510500",
        action_type="split",
        ex_date=date(2022, 8, 29),
        published_at=date(2022, 8, 23),
        record_date=date(2022, 8, 26),
        share_multiplier=1.14539,
        share_rounding="ceil",
        source="sse_test",
    )
    restored = CorporateAction.parse_raw(action.json())
    schedule = (
        build_corporate_action_schedule(
            [restored], ["2022-08-26", "2022-08-29"], ["510500"]
        )
        .sliced(1, 2)
        .scaled(0.9)
        .with_withholding(0.2)
    )
    assert schedule.share_rounding_up.tolist() == [[True]]
    assert schedule.share_multipliers.tolist() == [[1.14539]]
    with pytest.raises(ValueError, match="multiple rounded"):
        build_corporate_action_schedule([action, action], ["2022-08-29"], ["510500"])
