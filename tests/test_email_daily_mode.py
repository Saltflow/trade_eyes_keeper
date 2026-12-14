"""
日报模式邮件测试（EvaluationReport 统一数据源）
"""

import os
import sys

import pandas as pd
from bs4 import BeautifulSoup

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


def _make_notifier():
    from src.notification.email_notifier import EmailNotifier

    return EmailNotifier(
        {
            "stocks": [],
            "email": {
                "sender_email": "t@t.com",
                "sender_password": "x",
                "receiver_email": "t@t.com",
            },
        }
    )


class TestDailyModeEmail:
    def test_daily_mode_hides_alert_section(self):
        notifier = _make_notifier()
        html = notifier._build_email_body(
            pd.DataFrame(),
        )
        assert "策略报警" not in html
        assert "策略信号扫描" not in html

    def test_empty_body_no_crash(self):
        notifier = _make_notifier()
        html = notifier._build_email_body(
            pd.DataFrame(),
        )
        assert "股票日报" in html or "股票提醒" in html or "<html" in html.lower()

    def test_daily_mode_uses_compact_valuation_matrix(self):
        notifier = _make_notifier()
        stock_data = pd.DataFrame(
            [
                {
                    "stock_code": "601728",
                    "stock_name": "中国电信",
                    "date": "2026-09-30",
                    "quote_status": "last_close",
                    "quote_as_of": "2026-09-30T15:00:00+08:00",
                    "open": 6.1,
                    "close": 6.2,
                    "high": 6.3,
                    "low": 6.0,
                    "ma60": 6.0,
                    "wma20": 6.1,
                    "dividend_per_share": 0.2,
                    "dividend_yield": 3.2,
                    "pe_ratio": 15.0,
                    "pb_ratio": 1.1,
                    "roe": 9.8,
                    "rsi": 55.0,
                    "macd_hist": 0.03,
                    "vol_ratio": 1.2,
                    "adx": 22.0,
                    "boll_pct_b": 0.6,
                }
            ]
        )

        html = notifier._build_email_body(stock_data)

        assert "完整行情矩阵" in html
        assert "PE" in html
        assert "PB" in html
        assert "隐含 Ke" in html
        assert "1 ÷ PE + 2%" in html
        assert "601728" in html
        assert "6.20" in html
        assert "15.0" in html
        assert "1.10" in html
        assert "8.7%" in html
        assert "锚值" not in html
        soup = BeautifulSoup(html, "html.parser")
        headings = soup.select(".section-heading, h1, h2, h3, h4, h5, h6")
        assert all("基本面" not in heading.get_text() for heading in headings)
        assert (
            "已有基本面独立保留"
            in soup.select_one(".watchlist-section .muted-note").get_text()
        )
        assert soup.select_one(".status-badge").get_text() == (
            "最近收盘 · 截至 2026-09-30 15:00:00+08:00"
        )
        assert "技术面" not in html
        assert "MACD柱" not in html
        assert "三市场决策板" not in html
        assert "参考持仓" not in html

    def test_daily_email_omits_weekly_nav_and_hides_holdings(self):
        notifier = _make_notifier()
        html = notifier._build_email_body(pd.DataFrame())

        assert "周 NAV 箱线图" not in html
        assert "nav-boxplot" not in html
        assert "2026-W01" not in html
        assert "2026-W01 100500" not in html
        assert "期末持仓" not in html
        assert "1000股" not in html
