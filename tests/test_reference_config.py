"""Manual accounts work without any strategy library or historical run."""

from pathlib import Path

import pytest
import yaml

from src.core import reference_config
from src.core.ref_portfolio import (
    RefPortfolioManager,
    adjust_reference_position,
    apply_reference_reset,
    prepare_reference_reset,
)


@pytest.fixture
def manual_config(tmp_path, monkeypatch):
    folder = tmp_path / "config"
    folder.mkdir()
    path = folder / "config.yaml"
    profiles = {
        "a_share": "a_share_cny",
        "hk": "hk_hkd",
        "us": "us_usd",
    }
    markets = {name: {"execution_profile": key} for name, key in profiles.items()}
    path.write_text(
        yaml.safe_dump({"optimizer": {"markets": markets}}), encoding="utf-8"
    )
    current = yaml.safe_load(reference_config.DEFAULT_PATH.read_text(encoding="utf-8"))
    registry = current["execution_profiles"]
    registry["hk_hkd"]["initial_capital"] = 50000
    isolated = folder / "accounts.yaml"
    isolated.write_text(
        yaml.safe_dump({"execution_profiles": registry}), encoding="utf-8"
    )
    monkeypatch.setattr(reference_config, "DEFAULT_PATH", isolated)
    return path


def test_new_accounts_and_manual_trades_need_no_strategy(manual_config: Path):
    plan = prepare_reference_reset(manual_config, "2026-11-01")
    assert plan["preview"]["initial_capital_per_market"]["hk"] == 50000
    assert "已重置" in apply_reference_reset(manual_config, plan)
    account = RefPortfolioManager(
        manual_config.parents[1] / "data/ref_portfolio_hk.yaml"
    )
    portfolio = account.load()
    assert portfolio.is_bound
    assert portfolio.cash == 50000
    assert portfolio.account_profile == "hk_hkd"
    assert not portfolio.strategy_id and not portfolio.strategy_run_id
    result = adjust_reference_position(manual_config, "buy", "hk", "00700", 100, 10)
    assert "已修改" in result
    updated = account.load()
    assert updated.account_profile == portfolio.account_profile
    assert updated.holdings["00700"].shares == 100
    assert not updated.trade_log[-1].strategy_id
    assert not (manual_config.parents[1] / "data/optimizer").exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("initial_capital", float("inf")),
        ("commission_rate", -1),
        ("fx_rates", {"hk": False}),
        ("withholding_rates", {"hk": 1}),
        ("lot_sizes", {"hk": 0.5}),
    ],
)
def test_invalid_profiles_fail_before_writing(manual_config, field, value):
    path = reference_config.DEFAULT_PATH
    registry = yaml.safe_load(path.read_text(encoding="utf-8"))
    registry["execution_profiles"]["hk_hkd"][field] = value
    path.write_text(yaml.safe_dump(registry), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid reference profile"):
        prepare_reference_reset(manual_config, "2026-11-01")
    assert not (manual_config.parents[1] / "data").exists()


def test_legacy_market_fields_do_not_select_or_load_a_strategy(manual_config):
    legacy = yaml.safe_load(manual_config.read_text(encoding="utf-8"))
    legacy["optimizer"]["markets"]["hk"]["strategy"] = "deleted_plugin"
    actual = reference_config.load_reference_profile("hk", legacy)
    assert actual == reference_config.load_reference_profile("hk", manual_config)
