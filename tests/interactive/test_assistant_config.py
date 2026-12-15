"""Configuration previews exercise real YAML routing and the market parser."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from src.core.config_store import ConfigStore
from src.core.schedule_manager import set_schedule_manager
from src.interactive.assistant.config_tools import (
    ConfigProposal,
    ConfigurationConflict,
    ConfigurationTools,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def config_tools(tmp_path, monkeypatch):
    directory = tmp_path / "project" / "config"
    directory.mkdir(parents=True)
    app = yaml.safe_load(
        (PROJECT_ROOT / "config/config.yaml.example").read_text(encoding="utf-8")
    )
    app["stocks"] = ["600036", "VOO"]
    app["llm"]["api_key"] = "stored-deepseek-secret"
    app["email"]["sender_password"] = "stored-email-secret"
    app["interactive"]["feishu"]["allowed_chat_ids"] = ["*"]
    app_path = directory / "config.yaml"
    app_path.write_text(yaml.safe_dump(app, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "runtime-api-secret")
    monkeypatch.setenv("EMAIL_PASSWORD", "runtime-email-secret")
    set_schedule_manager(None)
    from unittest.mock import Mock

    from src.instruments.classifier import detect_market

    resolver = Mock()
    resolver.resolve.side_effect = lambda code, market=None: {
        "code": code,
        "name": "fixture identity",
        "market": detect_market(code),
        "source": "test_quote",
    }
    yield ConfigurationTools(directory.parent, symbol_resolver=resolver)
    set_schedule_manager(None)


def _change(key, value):
    return {"key": key, "value": value}


def _app_store(tools):
    return ConfigStore(tools.project_root / "config/config.yaml")


def test_describe_only_exposes_allowlisted_values(config_tools):
    description = config_tools.describe()
    payload = json.dumps(description)
    assert "secret" not in payload
    assert "allowed_chat_ids" not in payload
    assert "api_key" not in payload
    keys = {entry["key"] for entry in description["fields"]}
    assert "stocks" in keys
    assert "skip_signals" not in keys
    assert "notification.feishu.enabled" in keys
    assert not any(
        key.startswith(
            (
                "optimizer.",
                "search.",
                "gate_profiles.",
                "walk_forward_profiles.",
                "execution_profiles.",
            )
        )
        for key in keys
    )
    assert "execution_params.commission_rate" not in keys
    assert "walk_forward.window_range_penalty" not in keys
    assert "search.solvers.local_genetic.budget" not in keys
    assert "scheduler.daily_report_triggers" not in keys
    assert "scheduler.daily_enabled" not in keys


def _announcement_fields(tools):
    return {
        item["key"]: item
        for item in tools.describe()["fields"]
        if item["key"].startswith("announcements.")
    }


def test_report_announcement_display_months_preview_and_apply(config_tools):
    key = "report.events.announcement_lookback_months"
    description = next(
        item for item in config_tools.describe()["fields"] if item["key"] == key
    )
    assert description["value"] == 2 and "已采集" in description["description"]
    before = _app_store(config_tools).path.read_bytes()
    (proposal,) = config_tools.propose([_change(key, 3)])
    assert _app_store(config_tools).path.read_bytes() == before
    assert "下次任务" in proposal["effect"]
    config_tools.apply(proposal)
    assert (
        _app_store(config_tools).load_raw()["report"]["events"][
            "announcement_lookback_months"
        ]
        == 3
    )
    for value in (0, 25, True, "2", 1.5):
        with pytest.raises((ValueError, TypeError)):
            config_tools.propose([_change(key, value)])
    _app_store(config_tools).update(lambda raw: raw["report"].pop("events"))
    assert (
        next(item for item in config_tools.describe()["fields"] if item["key"] == key)[
            "value"
        ]
        == 2
    )
    for value in (1, 24):
        (proposal,) = config_tools.propose([_change(key, value)])
        config_tools.apply(proposal)
        assert (
            _app_store(config_tools).load_raw()["report"]["events"][
                "announcement_lookback_months"
            ]
            == value
        )


def test_announcement_writable_fields_refresh_from_live_config(config_tools):
    values = {
        "enable": True,
        "days": 11,
        "dividend_days": 430,
        "enable_content_fetching": True,
        "enable_llm_extraction": False,
        "max_llm_calls_per_run": 3,
        "max_pdf_size_mb": 2.5,
        "api_key": "announcement-private-secret",
        "provider": {"password": "nested-private-secret"},
    }
    _app_store(config_tools).update(lambda raw: raw.update(announcements=values))
    fields = _announcement_fields(config_tools)
    assert len(fields) == 7
    for name, value in list(values.items())[:7]:
        row = fields[f"announcements.{name}"]
        assert row["value"] == value
        assert row["configured"] is True
        assert row["valid"] is True
        assert row["writable"] is True
    assert "secret" not in json.dumps(fields)
    _app_store(config_tools).update(lambda raw: raw["announcements"].update(days=17))
    assert _announcement_fields(config_tools)["announcements.days"]["value"] == 17
    writable = [
        item
        for item in config_tools.describe()["fields"]
        if not item["key"].startswith("announcements.")
    ]
    assert all(item["writable"] is True for item in writable)


def test_announcement_missing_is_not_reported_as_configured_default(config_tools):
    _app_store(config_tools).update(lambda raw: raw.pop("announcements", None))
    fields = _announcement_fields(config_tools)
    expected = {
        "enable": False,
        "days": 7,
        "dividend_days": 420,
        "enable_content_fetching": False,
        "enable_llm_extraction": False,
        "max_llm_calls_per_run": 5,
        "max_pdf_size_mb": 10,
    }
    for name, default in expected.items():
        row = fields[f"announcements.{name}"]
        assert row["configured"] is False
        assert row["value"] is None
        assert row["default"] == default
        assert row["default_source"] in {"main.py", "src/data/announcement_fetcher.py"}


@pytest.mark.parametrize(
    "value", ["hidden-private-secret", {"api_key": "private"}, ["secret"], None, True]
)
def test_announcement_invalid_integer_values_never_expose_raw_content(
    config_tools, value
):
    _app_store(config_tools).update(
        lambda raw: raw.update(announcements={"days": value})
    )
    row = _announcement_fields(config_tools)["announcements.days"]
    assert row["configured"] is True
    assert row["valid"] is False
    assert row["value"] is None
    assert row["default"] == 7
    assert "secret" not in json.dumps(row)
    before = _app_store(config_tools).path.read_bytes()
    with pytest.raises(ValueError) as exc:
        config_tools.propose([_change("announcements.days", 7)])
    assert "private" not in str(exc.value)
    assert "secret" not in str(exc.value)
    assert _app_store(config_tools).path.read_bytes() == before


@pytest.mark.parametrize(
    "name,value",
    [
        ("enable", 1),
        ("max_pdf_size_mb", float("nan")),
        ("max_pdf_size_mb", float("inf")),
        ("max_pdf_size_mb", 10**400),
    ],
)
def test_announcement_boolean_and_finite_numeric_types_are_checked(
    config_tools, name, value
):
    _app_store(config_tools).update(lambda raw: raw.update(announcements={name: value}))
    row = _announcement_fields(config_tools)[f"announcements.{name}"]
    assert row["value"] is None
    assert row["valid"] is False
    assert row["configured"] is True
    before = _app_store(config_tools).path.read_bytes()
    with pytest.raises(ValueError):
        config_tools.propose(
            [_change(f"announcements.{name}", True if name == "enable" else 10)]
        )
    assert _app_store(config_tools).path.read_bytes() == before


def test_announcement_invalid_section_does_not_expose_original_value(config_tools):
    _app_store(config_tools).update(
        lambda raw: raw.update(announcements="private-secret")
    )
    fields = _announcement_fields(config_tools)
    assert all(row["valid"] is False for row in fields.values())
    assert "private-secret" not in json.dumps(fields)
    before = _app_store(config_tools).path.read_bytes()
    with pytest.raises(ValueError) as exc:
        config_tools.propose([_change("announcements.enable", True)])
    assert "private-secret" not in str(exc.value)
    assert _app_store(config_tools).path.read_bytes() == before


@pytest.mark.parametrize(
    "name,default",
    [
        ("enable", False),
        ("days", 7),
        ("dividend_days", 420),
        ("enable_content_fetching", False),
        ("enable_llm_extraction", False),
        ("max_llm_calls_per_run", 5),
        ("max_pdf_size_mb", 10),
    ],
)
def test_missing_announcement_can_be_explicitly_set_to_its_default(
    config_tools, name, default
):
    _app_store(config_tools).update(lambda raw: raw.pop("announcements", None))
    before = _app_store(config_tools).path.read_bytes()
    (proposal,) = config_tools.propose([_change(f"announcements.{name}", default)])
    assert _app_store(config_tools).path.read_bytes() == before
    assert proposal["diff"][0]["old"] is None
    assert proposal["diff"][0]["old_configured"] is False
    assert proposal["diff"][0]["default"] == default
    assert proposal["diff"][0]["new"] == default
    assert config_tools.apply(proposal)["status"] == "applied"
    assert _app_store(config_tools).load_raw()["announcements"][name] == default


@pytest.mark.parametrize(
    "name,value",
    [
        ("days", 1),
        ("days", 3650),
        ("dividend_days", 1),
        ("dividend_days", 3650),
        ("max_llm_calls_per_run", 0),
        ("max_llm_calls_per_run", 1000),
        ("max_pdf_size_mb", 0.1),
        ("max_pdf_size_mb", 100),
    ],
)
def test_announcement_boundary_values_preview_and_apply(config_tools, name, value):
    _app_store(config_tools).update(lambda raw: raw.update(announcements={}))
    before = _app_store(config_tools).path.read_bytes()
    (proposal,) = config_tools.propose([_change(f"announcements.{name}", value)])
    assert _app_store(config_tools).path.read_bytes() == before
    assert proposal["diff"][0]["new"] == value
    config_tools.apply(proposal)
    assert _app_store(config_tools).load_raw()["announcements"][name] == value


@pytest.mark.parametrize(
    "name,value",
    [
        ("enable", 1),
        ("enable", "true"),
        ("enable_content_fetching", "false"),
        ("enable_llm_extraction", 0),
        ("days", 0),
        ("days", 3651),
        ("days", True),
        ("dividend_days", 0),
        ("dividend_days", 3651),
        ("dividend_days", 1.5),
        ("max_llm_calls_per_run", -1),
        ("max_llm_calls_per_run", 1001),
        ("max_llm_calls_per_run", False),
        ("max_pdf_size_mb", 0.09),
        ("max_pdf_size_mb", 100.01),
        ("max_pdf_size_mb", True),
        ("max_pdf_size_mb", float("nan")),
        ("max_pdf_size_mb", float("inf")),
        ("max_pdf_size_mb", 10**400),
    ],
)
def test_announcement_bad_new_value_cannot_create_or_apply_proposal(
    config_tools, name, value
):
    _app_store(config_tools).update(lambda raw: raw.update(announcements={}))
    before = _app_store(config_tools).path.read_bytes()
    with pytest.raises(ValueError):
        config_tools.propose([_change(f"announcements.{name}", value)])
    assert _app_store(config_tools).path.read_bytes() == before


@pytest.mark.parametrize(
    "name,old,new",
    [
        ("days", 5000, 30),
        ("dividend_days", -10, 420),
        ("max_llm_calls_per_run", 1001, 5),
        ("max_pdf_size_mb", 200, 10),
    ],
)
def test_announcement_valid_numeric_old_value_outside_new_range_can_be_repaired(
    config_tools, name, old, new
):
    _app_store(config_tools).update(lambda raw: raw.update(announcements={name: old}))
    (proposal,) = config_tools.propose([_change(f"announcements.{name}", new)])
    assert proposal["diff"][0]["old"] == old
    assert proposal["diff"][0]["old_configured"] is True
    config_tools.apply(proposal)
    assert _app_store(config_tools).load_raw()["announcements"][name] == new


def test_announcement_multi_field_change_is_one_atomic_proposal_preserving_secrets(
    config_tools,
):
    _app_store(config_tools).update(
        lambda raw: raw.update(
            announcements={"private_api_key": "announcement-private-secret"}
        )
    )
    before = _app_store(config_tools).load_raw()
    changes = {
        "enable": True,
        "days": 14,
        "dividend_days": 500,
        "enable_content_fetching": True,
        "enable_llm_extraction": True,
        "max_llm_calls_per_run": 6,
        "max_pdf_size_mb": 12.5,
    }
    proposals = config_tools.propose(
        [_change(f"announcements.{key}", value) for key, value in changes.items()]
    )
    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal["target"] == "config/config.yaml"
    assert len(proposal["diff"]) == 7
    assert "secret" not in json.dumps(proposal)
    assert _app_store(config_tools).load_raw() == before
    expected = deepcopy(before)
    expected["announcements"].update(changes)
    result = config_tools.apply(proposal)
    assert result["status"] == "applied"
    assert "下次" in result["effect"]
    assert _app_store(config_tools).load_raw() == expected


def test_announcement_proposal_rejects_stale_preview_after_independent_update(
    config_tools,
):
    _app_store(config_tools).update(lambda raw: raw.update(announcements={"days": 7}))
    (proposal,) = config_tools.propose([_change("announcements.days", 14)])
    _app_store(config_tools).update(lambda raw: raw.update(skip_search=["600036"]))
    before = _app_store(config_tools).path.read_bytes()
    with pytest.raises(ConfigurationConflict):
        config_tools.apply(proposal)
    assert _app_store(config_tools).path.read_bytes() == before


def test_announcement_credentials_stay_outside_writable_registry(config_tools):
    for key in (
        "announcements.api_key",
        "announcements.password",
        "announcements.provider",
    ):
        with pytest.raises(ValueError, match="不可修改"):
            config_tools.propose([_change(key, "override")])


@pytest.mark.parametrize(
    "key,value",
    [
        ("llm.api_key", "override"),
        ("interactive.feishu.allowed_chat_ids", []),
        ("interactive.feishu.enabled", False),
        ("assistant.docker.network", "host"),
        ("optimizer.output_dir", "../"),
        ("optimizer.markets.a_share.search.evaluation_backend", "scalar"),
        ("execution_params.commission_rate", 0.01),
        ("walk_forward.window_range_penalty", 0.8),
        ("search.solvers.local_genetic.budget", 1000),
        ("skip_signals", ["600036"]),
        ("skip_search", ["600036"]),
        ("optimizer.markets.a_share.strategy", "percentile"),
        ("optimizer.markets.a_share.solver_id", "random"),
        ("optimizer.markets.a_share.solver_config.budget", 1000),
        ("optimizer.markets.a_share.search.workers", 2),
        ("execution_profiles.a_share_cny.commission_rate", 0.001),
        ("walk_forward_profiles.a_share_84m.num_windows", 6),
        ("gate_profiles.standard.rules.maximum_drawdown.value", -20),
    ],
)
def test_rejects_credentials_permissions_paths_and_shadow_fields(
    config_tools, key, value
):
    before = _app_store(config_tools).path.read_bytes()
    with pytest.raises(ValueError, match="不可修改"):
        config_tools.propose([_change(key, value)])
    assert _app_store(config_tools).path.read_bytes() == before


@pytest.mark.parametrize(
    "key,value",
    [
        ("stocks", [600036]),
        ("stocks", ["600036", "600036"]),
        ("stocks", ["600036;python"]),
        ("notification.feishu.enabled", "false"),
        ("scheduler.run_time", "25:00"),
        ("scheduler.run_time", "9:30"),
        ("scheduler.daily_report_frequency", "monthly"),
        (
            "scheduler.daily_report_triggers",
            {
                "mode": "any",
                "conditions": [{"path": "__class__", "operator": "exists"}],
            },
        ),
        (
            "scheduler.brief_reports.morning_snapshot.triggers",
            {
                "mode": "xor",
                "conditions": [{"path": "placements", "operator": "non_empty"}],
            },
        ),
        ("scheduler.daily_report_weekday", True),
        ("scheduler.daily_report_weekday", 7),
        ("optimizer.markets.a_share.solver_config.budget", True),
        ("optimizer.markets.a_share.solver_config.budget", 10),
        ("optimizer.markets.a_share.solver_config.budget", 100.5),
        ("optimizer.markets.a_share.solver_id", []),
        ("optimizer.markets.a_share.solver_config.gene_mutation_rate", float("nan")),
        ("optimizer.markets.a_share.solver_config.random_immigrant_rate", 1.0),
        ("execution_profiles.a_share_cny.commission_rate", float("inf")),
        ("gate_profiles.standard.rules.maximum_drawdown.value", 3),
    ],
)
def test_rejects_bad_types_and_values(config_tools, key, value):
    with pytest.raises(ValueError):
        config_tools.propose([_change(key, value)])


def test_watchlist_preview_has_old_new_and_keeps_raw_credentials(config_tools):
    app_path = _app_store(config_tools).path
    before = app_path.read_bytes()
    (proposal,) = config_tools.propose([_change("stocks", ["600036", "VOO", "00883"])])
    assert app_path.read_bytes() == before
    assert proposal["target"] == "config/config.yaml"
    assert proposal["diff"][0]["old"] == ["600036", "VOO"]
    assert proposal["diff"][0]["new"] == ["600036", "VOO", "00883"]
    assert (
        ConfigProposal.from_dict(json.loads(json.dumps(proposal))).to_dict() == proposal
    )
    result = config_tools.apply(proposal)
    assert result["status"] == "applied"
    raw = _app_store(config_tools).load_raw()
    assert raw["stocks"] == ["600036", "VOO", "00883"]
    assert raw["llm"]["api_key"] == "stored-deepseek-secret"
    assert raw["email"]["sender_password"] == "stored-email-secret"
    assert raw["interactive"]["feishu"]["allowed_chat_ids"] == ["*"]
    assert "runtime-api-secret" not in app_path.read_text(encoding="utf-8")
    assert "runtime-email-secret" not in app_path.read_text(encoding="utf-8")
    with pytest.raises(ConfigurationConflict):
        config_tools.apply(proposal)


def test_concurrent_change_invalidates_preview_instead_of_overwriting(config_tools):
    (proposal,) = config_tools.propose([_change("stocks", ["00883"])])
    _app_store(config_tools).update(lambda raw: raw.update(skip_search=["VOO"]))
    with pytest.raises(ConfigurationConflict, match="配置已变化"):
        config_tools.apply(proposal)
    raw = _app_store(config_tools).load_raw()
    assert raw["stocks"] == ["600036", "VOO"]
    assert raw["skip_search"] == ["VOO"]


def test_revision_is_checked_after_store_acquires_lock(config_tools, monkeypatch):
    (proposal,) = config_tools.propose([_change("stocks", ["00883"])])
    original = ConfigStore.update
    injected = False

    def interleaved_update(store, mutate, **kwargs):
        nonlocal injected
        if store.path == _app_store(config_tools).path and not injected:
            injected = True
            original(store, lambda raw: raw.update(skip_search=["600036"]))
        return original(store, mutate, **kwargs)

    monkeypatch.setattr(ConfigStore, "update", interleaved_update)
    with pytest.raises(ConfigurationConflict):
        config_tools.apply(proposal)
    assert _app_store(config_tools).load_raw()["skip_search"] == ["600036"]


def test_concurrent_confirmation_writes_once(config_tools):
    (proposal,) = config_tools.propose([_change("stocks", ["VOO"])])

    def apply():
        try:
            return config_tools.apply(proposal)["status"]
        except ConfigurationConflict:
            return "stale"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: apply(), range(2)))
    assert sorted(results) == ["applied", "stale"]


def test_forged_proposal_path_or_diff_is_rejected(config_tools):
    (proposal,) = config_tools.propose([_change("stocks", ["00883"])])
    forged = deepcopy(proposal)
    forged["target"] = "../../other/config.yaml"
    with pytest.raises(ValueError, match="目标"):
        config_tools.apply(forged)
    forged["target"] = "config/optimizer_constraints.yaml"
    with pytest.raises(ValueError, match="目标"):
        config_tools.apply(forged)
    forged = deepcopy(proposal)
    forged["diff"][0]["old"] = ["different"]
    with pytest.raises(ConfigurationConflict, match="影响范围"):
        config_tools.apply(forged)




def test_retired_optimizer_schedule_is_neither_exposed_nor_writable(config_tools):
    values = {
        "optimize_enabled": True,
        "optimize_time": "02:00",
        "optimize_misfire_grace_seconds": 7200,
    }
    store = _app_store(config_tools)
    store.update(lambda raw: raw["scheduler"].update(values))
    store.update(
        lambda raw: raw["scheduler"]["brief_reports"].append(
            {"id": "optimize", "run_time": "02:00", "enabled": True}
        )
    )
    before = store.path.read_bytes()
    keys = {item["key"] for item in config_tools.describe()["fields"]}
    assert not any(key.startswith("scheduler.brief_reports.optimize.") for key in keys)
    for key, value in values.items():
        name = f"scheduler.{key}"
        assert name not in keys
        with pytest.raises(ValueError, match="不可修改"):
            config_tools.propose([_change(name, value)])
    assert store.path.read_bytes() == before














def test_malformed_yaml_error_never_echoes_secret_line(config_tools):
    (proposal,) = config_tools.propose([_change("stocks", ["00883"])])
    store = _app_store(config_tools)
    store.path.write_text("llm: [stored-secret: ", encoding="utf-8")
    for action in (config_tools.describe, lambda: config_tools.apply(proposal)):
        with pytest.raises(ValueError, match="无法解析") as caught:
            action()
        assert "stored-secret" not in str(caught.value)


@pytest.fixture
def legacy_clocks(config_tools):
    # The shipped five-slot example already includes both additions. Exercise
    # migration from the previous three-slot layout in the disposable YAML only.
    def previous(raw):
        scheduler = raw["scheduler"]
        scheduler["data_collection_mode"] = "interval"
        scheduler["brief_reports"] = [
            item for item in scheduler["brief_reports"]
            if item["run_time"] in {"09:50", "14:30"}
        ]

    _app_store(config_tools).update(previous)
    return config_tools


def test_configured_collection_slots_are_idempotent(config_tools):
    before = _app_store(config_tools).path.read_bytes()
    assert config_tools.propose(
        [_change("scheduler.collection_slots", [
            {"action": "add", "time": "11:00"},
            {"action": "add", "time": "13:30"},
        ])]
    ) == []
    assert _app_store(config_tools).path.read_bytes() == before


def test_collection_clock_lifecycle(legacy_clocks):
    config_tools = legacy_clocks
    from datetime import datetime

    from src.personal_monitor.tasks import market_deadlines

    store = _app_store(config_tools)
    store.update(
        lambda raw: raw["scheduler"].update(data_collection_mode="three_daily")
    )
    original = store.load_raw()["scheduler"]
    key = "scheduler.collection_slots"

    def propose(*ops):
        return config_tools.propose([_change(key, list(ops))])

    adds = [{"action": "add", "time": t} for t in ("11:00", "13:30")]
    (preview,) = propose(*adds)
    assert store.load_raw()["scheduler"] == original
    assert [r["time"] for r in preview["diff"][0]["old"]] == ["09:50", "14:30", "19:00"]
    receipt = config_tools.apply(preview)["collection_schedule"]
    assert [r["time"] for r in receipt["slots"]] == [
        "09:50",
        "11:00",
        "13:30",
        "14:30",
        "19:00",
    ]
    assert all(
        r["skip_weekends"] and r["misfire_grace_seconds"] == 900
        for r in receipt["slots"][1:3]
    )
    assert all(
        next_time[11:16] == slot["time"]
        for slot, next_time in zip(
            receipt["slots"], receipt["next_by_slot"], strict=True
        )
    )
    assert propose(*adds) == []
    move = {"action": "move", "time": "19:00", "to": "18:30"}
    config_tools.apply(propose(move)[0])
    assert propose(move) == []
    slots = next(
        f["value"] for f in config_tools.describe()["fields"] if f["key"] == key
    )
    assert slots[-1] == {
        "time": "18:30",
        "skip_weekends": False,
        "misfire_grace_seconds": 3600,
    }
    clears = [{"action": "remove", "time": r["time"]} for r in slots]
    assert config_tools.apply(propose(*clears)[0])["collection_schedule"]["slots"] == []
    assert propose(*clears) == []
    assert market_deadlines(
        store.load_raw(), datetime.fromisoformat("2026-11-23T10:00+08:00")
    ) == (None, None)
    saved = store.load_raw()["scheduler"]
    assert saved["run_time"] == original["run_time"]
    assert saved["brief_reports"] == [
        dict(b, collection_enabled=False) for b in original["brief_reports"]
    ]


def test_collection_preview_rechecks_revision_and_operations(legacy_clocks):
    config_tools = legacy_clocks
    key = "scheduler.collection_slots"
    before = _app_store(config_tools).path.read_bytes()
    for op in (
        {"action": "add", "time": "11:00:00"},
        {"action": "move", "time": "09:50", "to": "14:30"},
        {"action": "add", "time": "11:00", "enabled": True},
        {"action": "add", "time": "11:00", "skip_weekends": "true"},
    ):
        with pytest.raises(ValueError):
            config_tools.propose([_change(key, [op])])
    assert _app_store(config_tools).path.read_bytes() == before
    (first,) = config_tools.propose(
        [_change(key, [{"action": "add", "time": "11:00"}])]
    )
    (second,) = config_tools.propose(
        [_change(key, [{"action": "add", "time": "13:30"}])]
    )
    assert first["diff"][0]["previous_mode"] == "interval"
    assert first["diff"][0]["collection_mode"] == "three_daily"
    config_tools.apply(first)
    with pytest.raises(ConfigurationConflict):
        config_tools.apply(second)
