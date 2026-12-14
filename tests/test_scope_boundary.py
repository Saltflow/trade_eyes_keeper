"""Release checks for TEK monitoring and the external XBorder adapter."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from src.interactive.assistant.project_tools import tool_allowed, tool_group
from src.interactive.assistant.service import FeishuAssistant
from src.interactive.command_parser import ErrorCommand, parse_command

ROOT = Path(__file__).resolve().parents[1]
VALUATION = {"valuation_get", "valuation_report", "valuation_assumption"}
LINES = {"valuation_trigger_preview", "valuation_trigger_confirm"}


@pytest.mark.parametrize("enabled", [True, False])
def test_monitoring_tools_have_no_native_research_provider(enabled):
    host = SimpleNamespace(valuation=enabled, valuation_triggers=enabled)
    schemas = FeishuAssistant._tool_schemas(host)
    names = {item["function"]["name"] for item in schemas}
    assert len(names) == len(schemas)
    assert len(names) == (44 if enabled else 39)
    assert all(tool_group(name) for name in names)
    assert {"report_request", "trigger_manage", "announcement_manage"} <= names
    assert {"data_read", "personal_monitor_status", "reference_portfolio"} <= names
    assert not any("research" in name or "backtest" in name for name in names)
    assert names.isdisjoint(
        {
            "calculate_gordon_ke_sensitivity",
            "query_stock_fundamentals",
            "fetch_stock_fundamentals",
            "fetch_a_share_report",
        }
    )
    assert {n for n in names if n.startswith("valuation_")} == (
        VALUATION | LINES if enabled else set()
    )
    for name in LINES:
        assert tool_allowed(name, {"research", "triggers"})
        assert tool_allowed(name, {"research", "personal"})
        assert not tool_allowed(name, {"research"})
        assert not tool_allowed(name, {"triggers"})


def test_removed_commands_cannot_dispatch():
    for cmd in ("/mode", "/backtest 601919 2024-01-01 2024-12-31", "/optimize"):
        assert isinstance(parse_command(cmd), ErrorCommand)


def test_no_local_research_or_strategy_entrypoints():
    for directory in ("strategy", "search", "backtest", "research_pipeline"):
        assert not list((ROOT / "src" / directory).rglob("*.py"))
    assert not list((ROOT / "scripts").glob("backtest_*.py"))
    assert not (ROOT / "scripts/financial_pipeline.py").exists()
    assert not (ROOT / "src/interactive/assistant/research_worker.py").exists()


def test_existing_profiles_are_read_only(tmp_path):
    from src.instruments.audit import load_latest_audit

    assert load_latest_audit(tmp_path) is None
    latest = tmp_path / "latest.json"
    latest.write_text("invalid", encoding="utf-8")
    assert load_latest_audit(tmp_path) is None
    raw = '{"generated_at":"2026-12-01T11:00:00","evaluation_date":"2026-12-01","profiles":[]}'
    latest.write_text(raw, encoding="utf-8")
    assert load_latest_audit(tmp_path).evaluation_date.isoformat() == "2026-12-01"
    assert latest.read_text(encoding="utf-8") == raw
