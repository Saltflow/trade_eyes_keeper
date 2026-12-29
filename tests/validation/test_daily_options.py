"""Report selection keeps the engine's option order and signs."""

from datetime import datetime

import pytest

from src.valuation import daily_options as report


@pytest.fixture
def result():
    return {
        "evaluated": 6,
        "passing": 0,
        "candidate": None,
        "next": "2026-12-29",
        "spot": 3.971,
        "chain": [
            {
                "code": "10013093",
                "side": "C",
                "strike": 4,
                "expiry": "2027-02-24",
                "bid": 0.0698,
            },
            {
                "code": "10013094",
                "side": "C",
                "strike": 4.1,
                "expiry": "2027-02-24",
                "ask": 0.0389,
            },
        ],
        "priced": [
            {
                "strategy": "bear_call",
                "chosen": "history",
                "samples": 100,
                "entry": "2026-12-29",
                "expiry": "2027-02-24",
                "dte": 57,
                "sell": "10013093",
                "buy": "10013094",
                "bid": 0.0698,
                "ask": 0.0389,
                "sell_premium": 698,
                "buy_premium": 389,
                "credit": 309,
                "required": 475.54,
                "short_margin_estimate": 6219,
                "locked": 1200,
                "reserve": 5019,
                "peak": 6614,
                "cost": 12,
                "loss": 0.443,
                "net": -114.9,
                "p10": -703,
                "p90": 297,
                "option_limit": 703,
                "annual_return": -0.111,
                "depth": 3,
                "funded": True,
            }
        ],
    }


def test_partial_coverage_and_no_substitution(result):
    text = report._direction(result, "bear_call")
    assert "可比范围内未达标" in text and "可比 1/6" in text
    assert "P10 -703 / P90 +297" in text and "最低净收 475.54" in text
    assert "开仓保证金约 6219 · 组合维持 1200" in text
    row = result["priced"][0]
    row["funded"] = False
    assert "上限内无组合" in report._direction(result, "bear_call")
    row.update(funded=True, annual_return=0.1, net=100, required=250)
    result.update(candidate=row, passing=1)
    assert "1 组达标" in report._direction(result, "bear_call")
    with pytest.raises(ValueError):
        report._direction(result, "bull_call")
    del row["p90"]
    assert "缺利润分位" in report._direction(result, "bear_call")


def test_two_batches_no_rules_or_retries(monkeypatch, result):
    calls = []

    def batch(runner, symbol, requests, cancelled, deadline, mode, day):
        calls.append(symbol)
        assert [r["strategy"] for r in requests] == ["bear_call", "bull_call"]
        if symbol == "588000":
            raise report.Rejected("timeout")
        yield result
        yield {"error": "option_incomplete_quotes"}

    class BeforeOpen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 29, 8, tzinfo=tz)

    monkeypatch.setattr(report, "datetime", BeforeOpen)
    monkeypatch.setattr(report, "batch", batch)
    conf = {
        "interactive": {
            "feishu": {
                "assistant": {
                    "valuation": {
                        "enabled": True,
                        "python": "test",
                        "engine": "test",
                    }
                }
            }
        }
    }
    assert report.daily_options({}) == ()
    assert report.daily_options({**conf, "report": {"daily_options": False}}) == ()
    blocks = report.daily_options(conf)
    assert sorted(calls) == ["510300", "588000"]
    assert "2026-12-28 收盘" in blocks[1] and "可比范围内未达标" in blocks[1]
    assert "双边报价不足" in blocks[1]
    assert "估值超时" in blocks[2] and "达标" not in blocks[2]


def test_no_previous_close_during_lunch():
    at = datetime(2026, 12, 29, 12, tzinfo=report.CN)
    assert "午休" in report._symbol(None, "510300", at, 0)


def test_intraday_snapshot_stays_separate_from_close(monkeypatch, result):
    from datetime import timedelta

    from src.triggers.facts import MAX_LIVE_QUOTE_AGE_SECONDS

    at = datetime(2026, 12, 29, 10, tzinfo=report.CN)

    class DuringSession(datetime):
        @classmethod
        def now(cls, tz=None):
            return at

    def intraday(runner, symbol, requests, cancelled, deadline, mode, day):
        assert mode == "intraday" and day == at.date()
        yield result
        yield {"error": "option_incomplete_quotes"}

    monkeypatch.setattr(report, "datetime", DuringSession)
    monkeypatch.setattr(report, "batch", intraday)
    result.update(quote_time=at.isoformat(), observed_at=at.isoformat())
    text = report._symbol(None, "510300", at, 0)
    assert "10:00:00" in text and "P90 +297" in text and "收盘" not in text

    old = at - timedelta(seconds=MAX_LIVE_QUOTE_AGE_SECONDS + 1)
    result.update(quote_time=old.isoformat(), observed_at=old.isoformat())
    text = report._symbol(None, "510300", at, 0)
    assert "时间无效" in text and "达标" not in text and "P90" not in text
