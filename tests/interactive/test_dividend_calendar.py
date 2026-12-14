"""The first raw page must never decide the next public dividend date."""

from datetime import datetime, timedelta

from src.interactive.assistant import dividend_calendar as dates


def event(today, **kwargs):
    return {
        "code": "09999",
        "ex_date": (today - timedelta(days=12)).isoformat(),
        "payment_date": today.isoformat(),
        "cash_per_share": 0.117,
        "currency": "USD",
        "source": "hk_dividend_schedule",
        **kwargs,
    }


def test_filter_before_paging_and_reverify_later_rows(monkeypatch):
    now = datetime(2026, 12, 14, 10, 27, tzinfo=dates.ZONE)
    today = now.date()
    old = event(today - timedelta(days=60))
    data = [old] * 340 + [event(today), event(today, code="01339")]
    snap = {"dividend_schedule": {"as_of": "2026-12-11", "events": data}}
    calls = []

    def fetch(cfg, code, day, *args):
        calls.append(code)
        assert day == today
        return [event(today, published_at="2026-11-19")], True

    monkeypatch.setattr(dates, "_fetch", fetch)
    view = dates.calendar({"stocks": ["09999"]}, snap, now, refresh=True)
    assert calls == ["09999"]
    assert view["scanned"] == 342 and view["total"] == 1
    row = view["events"][0]
    assert (
        row["date"] == "2026-12-14"
        and row["stage"] == "payment_date"
        and row["checked_now"]
    )
    assert "今天" in dates.render(view)
    assert "0.117 USD" in dates.render(view)


def test_change_and_cancellation(monkeypatch):
    now = datetime(2026, 12, 14, 1, tzinfo=dates.ZONE)
    today = now.date()
    snap = {"dividend_schedule": {"events": [event(today, published_at="2026-11-19")]}}
    fresh = event(today, payment_date="2026-12-21", published_at="2026-12-12")
    monkeypatch.setattr(dates, "_fetch", lambda *a: ([fresh], True))
    view = dates.calendar({}, snap, now, code="09999", refresh=True)
    assert [x["date"] for x in view["events"]] == ["2026-12-21"]
    fresh["cancelled"] = True
    assert not dates.calendar({}, snap, now, code="09999", refresh=True)["events"]


def test_partial_source_and_zero_results(monkeypatch):
    now = datetime(2026, 12, 13, 17, tzinfo=dates.ZONE)
    monkeypatch.setattr(dates, "_fetch", lambda *a: ([], False))
    snap = {"dividend_schedule": {"events": [event(now.date())]}}
    view = dates.calendar({}, snap, now, code="09999", refresh=True)
    assert not view["events"][0]["checked_now"]
    assert "待复核" in dates.render(view)
    empty = dates.calendar({}, snap, now, code="01339", refresh=True)
    assert "暂不能断定" in dates.render(empty)


def test_only_factual_queries():
    snap = {"stocks_data": {"09999": {"stock_name": "网易"}}}
    assert (
        dates.date_query("网易最近要派息吗？", "", snapshot_loader=lambda: snap)
        == dates.CALENDAR + ":09999"
    )
    question = "下次监控标的分红状态变更是啥时候？"
    assert dates.date_query(question, "") == dates.CALENDAR
    assert dates.date_query("不是，你连这都不知道？", question) == dates.CALENDAR
    assert dates.date_query("09999不是最近要派息吗", "") == dates.CALENDAR + ":09999"
    for text in [
        "下次监控池分红提醒我",
        "下一次监控池分红日报",
        "监控池最近分红率",
        "09999最近派息到账没有",
        "取消09999下次派息提醒",
    ]:
        assert not dates.date_query(text, "")
