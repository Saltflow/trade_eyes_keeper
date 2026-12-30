import pytest

from src.valuation.brief import card_elements, snapshot_brief
from src.valuation.completion import _summary, foreground
from src.valuation.snapshots import select


def test_ack_only_promises_registered_delivery():
    reply = {"state": "running", "data": {"request": {"symbols": ["01339"]}}}
    assert foreground(reply, "") is None
    reply["data"]["notify_on_completion"] = True
    assert foreground(reply, "") == "正在估算 01339，完成后会在这里回复。"


def test_same_filtered_valuation_and_native_table():
    names = ["low", "base", "high"]
    bench = {
        "model": {"parameters": [{"key": "payout", "label": "派息率", "unit": "%"}]},
        "recipe": {"parameters": {k: {"payout": 0.208571} for k in names}},
        "traces": {
            "base": {
                "terminal_mode": "finite_explicit_zero",
                "years": [{"calculation": {"roe": 0.0942}}] * 30,
            }
        },
    }
    scenario = {
        "label": "情景",
        "warnings": [],
        "terminal_mode": "finite_explicit_zero",
        "cash_flow_basis": "dps",
        "implied_discount_rate": 0.0672,
        "hurdle_prices_quote": {"0.07": 5.237, "0.05": 7.15},
    }
    stock = {"profile": "insurance_sotp", "scenarios": dict.fromkeys(names, scenario)}
    view = {
        "snapshot_id": "test",
        "price": 5.46,
        "quote_as_of": "2026-12-29",
        "currency": "HKD",
        "brief": snapshot_brief({"workbench": bench}, stock),
        "grid": [0.07, 0.05],
        "scenarios": stock["scenarios"],
        "gaps": [],
        "warnings": [
            "同行 0001.HK 行情未取得复权序列，不提供历史全收益。",
            "同行 0002.HK 已跳过",
        ],
    }
    item = select(view, {"scenarios": ["base"], "hurdles": [0.07]})
    text = foreground({"data": {"items": [item]}}, "估值01339")
    assert text.endswith(_summary(item))
    assert "悲观" not in text and "7.15" not in text and "0001.HK" not in text
    assert all(x in text for x in ("30年", "6.72%", "0002.HK", "5.46"))
    head, table, tail = card_elements(text)
    assert table["tag"] == "table" and table["columns"][1]["display_name"] == "基准"
    assert [r["c1"] for r in table["rows"]] == ["20.86%", "9.42%", "5.24"]
    assert "快照" in tail["content"] and "终值为零" in head["content"]
    assert "悲观" in _summary(select(view, {}))


@pytest.mark.parametrize(
    "model",
    [
        "holding",
        "coal",
        "nuclear",
        "nuclear_platform",
        "unit_sales",
        "oil_gas",
        "statement",
        "insurance_sotp",
        "insurance",
        "future",
    ],
)
def test_business_scenarios_use_the_original_model(model):
    card = {"description": "原文", "scenarios": {"base": "本次模型假设"}}
    bench = {"business": card, "recipe": {"model_id": model}}
    stock = {"profile": model, "scenarios": {"base": {}}}
    value = snapshot_brief({"workbench": bench}, stock)
    assert value["logic"] == "原文"
    assert value["cases"]["base"]["note"] == "本次模型假设"
    stock["profile"] = "bank"
    assert not snapshot_brief({"workbench": bench}, stock)


def test_first_period_and_assumption_comparison():
    bench = {
        "model": {
            "parameters": [{"label": "资产增长", "key": "asset_growth", "unit": "%"}]
        },
        "recipe": {
            "parameters": {"low": {"asset_growth": 0}, "base": {"asset_growth": 0.07}}
        },
        "traces": {
            "base": {
                "years": [
                    {"calculation": {"capital_constraint": {"effective_growth": 0.03}}}
                ]
            }
        },
    }
    stock = {"profile": "bank", "scenarios": {"low": {}, "base": {}}}
    brief = snapshot_brief({"workbench": bench}, stock)
    assert "只有资产增长不同" in brief["contrast"]
    assert dict(brief["cases"]["base"]["fields"]) == {
        "资产增长（约束前）": "7.00%",
        "首期实际采用资产增速": "3.00%",
    }
    assert dict(brief["cases"]["low"]["fields"])["资产增长（约束前）"] == "0.00%"


@pytest.mark.parametrize(
    "model,label",
    [("coal", "首期自产煤价（元/吨）"), ("oil_gas", "首期油价（美元/桶）")],
)
def test_no_business_card_reads_first_observation(model, label):
    bench = {"traces": {"base": {"years": [{"calculation": {"price": 67.89}}]}}}
    brief = snapshot_brief(
        {"workbench": bench}, {"profile": model, "scenarios": {"base": {}}}
    )
    assert dict(brief["cases"]["base"]["fields"])[label] == "67.89"


def test_unvalued_displays_the_original_reason():
    reason = "官方股份取证未通过：pypdf解析器不可用"
    stock = {"profile": "insurance_sotp", "scenarios": {}}
    bundle = {"caveats": [{"action": "pause_valuation", "user_text": reason}]}
    view = {
        **stock,
        "brief": snapshot_brief(bundle, stock),
        "grid": [],
        "gaps": ["unvalued"],
    }
    assert reason in _summary(select(view, {}))


def test_paths_and_units_come_from_the_snapshot():
    model = {
        "parameters": [
            {"key": "net_margin", "label": "净利率", "unit": "%"},
            {"key": "revenue_growth", "label": "增速", "unit": "%"},
            {"key": "issue_price_fin", "label": "增发价", "unit": "财报币/股"},
        ]
    }
    params = {"net_margin": 0.1, "revenue_growth": [-0.05, 0], "issue_price_fin": 4.5}
    bench = {"model": model, "recipe": {"parameters": {"base": params}}}
    stock = {
        "profile": "statement",
        "financial_currency": "CNY",
        "scenarios": {"base": {}},
    }
    brief = snapshot_brief({"workbench": bench}, stock)
    assert dict(brief["cases"]["base"]["fields"]) == {
        "净利率（目标）": "10.00%",
        "增速（逐年）": "-5.00%→0.00%",
        "增发价（CNY/股）": "4.5",
    }
