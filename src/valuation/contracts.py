"""Strict Pi and producer boundaries. Never import or execute the engine here."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from zoneinfo import ZoneInfo

from ..data.market_calendar import resolve_market_data_cutoff
from . import MAX_SYMBOLS, Rejected, funds, has_identifier, profiles, reference
from .identity import fund_product, resolve
from .profile_audit import verify_audit

HERE = Path(__file__).parent
PARAMETERS = json.loads((HERE / "valuation_get.json").read_bytes())
PARAMETERS["properties"]["symbols"]["maxItems"] = MAX_SYMBOLS
_REQUEST = Draft202012Validator(PARAMETERS)
_RESULT = Draft202012Validator(
    json.loads((HERE / "valuation_result.json").read_bytes())
)
_SCHEMA = (
    (HERE.parents[1] / "docs/design/xborder_export_v1.schema.json")
    .read_bytes()
    .replace(b"\r\n", b"\n")
)
if (
    hashlib.sha256(_SCHEMA).hexdigest()
    != "e16a0cfc6a4dcb18cbab14880ab515281609d20d3a887be3e5c711316810faae"
):
    raise RuntimeError("XBorder v1 schema digest mismatch")
_EXPORT = Draft202012Validator(json.loads(_SCHEMA), format_checker=FormatChecker())
ARTIFACTS = {"envelope": "envelope.json", "markdown": "report.md", "raw": "bundle.json"}


def validate_request(args: dict) -> dict:
    if not _REQUEST.is_valid(args) or any(
        type(x) not in (int, float) or (type(x) is float and not math.isfinite(x))
        for x in args.get("hurdles", [])
    ):
        raise Rejected("invalid_request", "parse", "请核对操作、标的数量和参数类型。")
    if args["op"] == "get":
        if args.get("product") in funds.PRODUCTS and any(
            fund_product(s) != args["product"] for s in args["symbols"]
        ):
            raise Rejected(
                "product_unsupported", "parse", "请按 ETF、REIT 或股票分别查询。"
            )
        return {"product": "stock", "refresh": False, **args}
    return args.copy()


def result(
    request_id: str,
    state: str,
    data: dict,
    error: dict | None = None,
    job_id: str | None = None,
    warnings: list | None = None,
) -> dict:
    obj = {
        "request_id": request_id,
        "state": state,
        "data": data,
        "error": error,
        "warnings": warnings or [],
    }
    if job_id:
        obj["job_id"] = job_id
    _RESULT.validate(obj)
    if state in ("queued", "running"):
        _require(
            {
                "stage",
                "submitted_at",
                "elapsed_seconds",
                "completed_symbols",
                "total_symbols",
            }
            <= data.keys()
        )
    if state in ("ready", "partial", "unvalued") and not (
        (
            state == "ready"
            and (
                isinstance(data.get("reports"), list)
                or (
                    data.get("snapshot_id")
                    and data.get("identity")
                    and re.fullmatch("[0-9a-f]{64}", data.get("report_sha256", ""))
                    and isinstance(data.get("markdown"), str)
                    and bool(data["markdown"])
                    and "offset" in data
                    and "next_offset" in data
                    and "total_chars" in data
                )
                or (
                    data.get("profile_id")
                    and data.get("profile_hash")
                    and data.get("overrides")
                    and data.get("identity")
                    and data.get("capability_version")
                    and "items" not in data
                )
            )
        )
        or (state == "partial" and data.get("run_id") and data.get("receipts"))
    ):
        _require(bool(data.get("items")))
        for item in data["items"]:
            if item["state"] in ("ready", "partial", "unvalued"):
                if item.get("product") in funds.PRODUCTS:
                    _require(
                        item["state"] == "ready"
                        and item.get("snapshot_id")
                        and item.get("fund", {}).get("scenarios")
                        and item["fund"].get("hurdles")
                        and item["fund"].get("quality")
                        and item.get("trigger_supported") is False
                    )
                    continue
                _require(
                    {
                        "identity",
                        "snapshot_id",
                        "currency",
                        "quote_as_of",
                        "generated_at",
                        "producer_version",
                        "model_version",
                        "valuation_basis",
                        "scenarios",
                        "gaps",
                        "cache_hit",
                    }
                    <= item.keys()
                )
    return obj


def _require(valid: bool, code: str = "invalid_package") -> None:
    if not valid:
        raise Rejected(code)


def _object(pairs: list) -> dict:
    value = dict(pairs)
    _require(len(value) == len(pairs))
    return value


def _number(value: str) -> float:
    number = float(value)
    _require(math.isfinite(number))
    return number


def decode_object(data: bytes) -> dict:
    value = json.loads(
        data.decode("utf-8"),
        object_pairs_hook=_object,
        parse_float=_number,
        parse_constant=_number,
    )
    _require(isinstance(value, dict))
    return value


def read_receipt(
    exit_code: int,
    stdout: bytes,
    symbol: str,
    *,
    version: str | None = None,
    profile_hash: str | None = None,
) -> dict:
    try:
        _require(len(stdout.splitlines()) == 1)
        receipt = decode_object(stdout)
        # Quote refusals contain structured source failures.
        # Do not expose arbitrary provider payloads through the Bot.
        if (
            exit_code == 1
            and receipt.get("error_code") == "ah_quote_unavailable"
            and receipt.get("status") == "error"
        ):
            notices = receipt.pop("caveats", None)
            _require(
                isinstance(notices, list)
                and len(notices) == 1
                and isinstance(notices[0], dict)
                and notices[0].get("code") == "AH_UNAVAILABLE"
                and notices[0].get("original_input") == symbol
            )
        has_quotes = not exit_code and "caveats" in receipt
        if has_quotes:
            _require(
                isinstance(receipt["caveats"], list)
                and receipt["caveats"]
                and all(
                    isinstance(n, dict) and n.get("code") in ("AH_SOURCE", "AH_SKIP")
                    for n in receipt["caveats"]
                )
            )
        v3 = receipt.get("schema") == funds.SCHEMA
        grid = receipt.get("schema") == funds.GRID
        sealed = "envelope_sha256" in receipt
        if sealed:
            _require(
                not exit_code
                and (grid or profile_hash is not None)
                and re.fullmatch("[0-9a-f]{64}", receipt["envelope_sha256"])
            )
        is_reference = receipt.get("reference") is True and not v3 and not grid
        if grid:
            _require(
                sealed
                and receipt["status"] == "ok"
                and receipt["reference"] is False
                and receipt["product"] == "etf"
                and profile_hash is None
            )
        elif v3:
            _require(
                not exit_code
                and receipt.get("status") == "ok"
                and type(receipt.get("reference")) is bool
                and receipt.get("product") in funds.PRODUCTS
            )
        elif is_reference:
            _require(
                not exit_code
                and receipt.get("schema") == reference.SCHEMA
                and receipt.get("status") == "ok"
                and profile_hash is None
            )
        if profile_hash is not None and not exit_code:
            _require(receipt.get("profile_hash") == profile_hash, "profile_mismatch")
        _require(
            set(receipt)
            == {
                "status",
                "published",
                "product",
                "symbol",
                "producer_version",
                "artifacts",
                "warnings",
                "error_code",
                "message",
            }
            | ({"reference", "schema"} if is_reference or v3 or grid else set())
            | ({"envelope_sha256"} if sealed else set())
            | ({"caveats"} if has_quotes else set())
            | (
                {"profile_hash"}
                if profile_hash is not None and not exit_code
                else set()
            )
        )
        producer = receipt["producer_version"]
        _require(
            has_identifier(producer) and (version is None or version == producer),
            "version_mismatch",
        )
        _require(
            isinstance(receipt["warnings"], list)
            and all(isinstance(w, str) for w in receipt["warnings"])
        )
        if exit_code:
            code = receipt["error_code"]
            _require(
                receipt["published"] is False
                and receipt["artifacts"] is None
                and isinstance(code, str)
                and re.fullmatch("[a-z_]+", code)
                and isinstance(receipt["message"], str)
                and receipt["status"] in ("unsupported", "error")
                and receipt["symbol"] in (None, symbol)
                and receipt["product"] in (None, "stock", "etf", "reit")
            )
            usage = receipt["status"] == "unsupported" or code in (
                "invalid_request",
                "invalid_profile",
                "invalid_path",
                "unit_mismatch",
            )
            _require(exit_code == (2 if usage else 1))
            if fund_product(symbol) and code in ("validation_error", "not_valued"):
                raise funds.refusal([receipt["message"]])
            detail = receipt["message"]
            if code == "ah_quote_unavailable" or "[ah_close]" in detail:
                # Upstream text may contain query strings. Forward only status codes and known failure labels.
                causes = []
                for provider in ("腾讯", "Yahoo", "东方财富"):
                    if provider not in detail:
                        continue
                    match = re.search(rf"{provider} HTTP ([45][0-9]{{2}})\b", detail)
                    reason = next(
                        (
                            s
                            for s in ("连接超时", "上游断开连接")
                            if f"{provider} {s}" in detail
                        ),
                        "未取得匹配行情",
                    )
                    causes.append(
                        f"{provider} HTTP {match[1]}"
                        if match
                        else f"{provider} {reason}"
                    )
                if not causes:
                    causes.append("证券或收盘日不一致")
                raise Rejected(
                    "market_data_missing",
                    "calculation",
                    f"{symbol} 收盘及月线核验失败，{'，'.join(causes)}。未使用旧报价。",
                )
            if "[hk_shares]" in detail:
                raise Rejected(
                    "share_evidence_missing", "calculation",
                    "未能用港交所月报核实股本日期、股数或月末后的股份变动，已停止出价。",
                )
            for tag, message in (
                ("us_listing", "无法用 SEC 和交易所目录确认单一普通股，未混用其他股类。"),
                ("us_shares", "未能核实美股最新定期报告的普通股股数及日期，已暂停估值。"),
                ("us_currency", "无法核实美股最新 10-K 的美元财报口径，已暂停估值。"),
                ("us_close", "未取得交易日、币种和证券代码一致的美股收盘价。"),
            ):
                if f"[{tag}]" in detail:
                    raise Rejected(tag, "calculation", message)
            if "403 Client Error" in detail and "stockanalysis.com/" in detail:
                raise Rejected(code, "calculation", "StockAnalysis 拒绝了资料请求（HTTP 403）。")
            if "429 Client Error" in detail and "finance.yahoo.com/" in detail:
                raise Rejected(code, "calculation", "Yahoo Finance 行情接口限流（HTTP 429）。")
            if "[hk_close]" in detail:
                raise Rejected(
                    "market_data_missing", "calculation",
                    "未取得匹配的港股收盘价和月线，未用盘中价或旧报价代替。",
                )
            if "403 Client Error" in detail and "finance.yahoo.com/v8/finance/chart/" in detail:
                raise Rejected(
                    "chart_forbidden", "calculation",
                    "Yahoo Finance 拒绝了历史行情请求（HTTP 403），无法核算估值。",
                )
            if "403 Client Error" in detail or "[source_unavailable]" in detail:
                raise Rejected(code, "calculation", "XBorder 无法访问上游资料源，本次未获得有效估值。请稍后重试。")
            raise Rejected(code, "calculation")
        _require(
            receipt["published"] is True
            and receipt["artifacts"] == ARTIFACTS
            and receipt["error_code"] is None
            and receipt["message"] is None
        )
        _require(receipt["symbol"] == symbol, "identity_mismatch")
        product = fund_product(symbol) or "stock"
        _require(receipt["product"] == product, "product_unsupported")
        if product in funds.PRODUCTS:
            _require(resolve(symbol, product)["symbol"] == symbol, "identity_mismatch")
            _require(profile_hash is None, "profile_mismatch")
            if receipt["status"] == "unvalued":
                raise funds.refusal(receipt["warnings"])
            if (
                product == "reit"
                and not v3
                and not is_reference
                and symbol not in funds.V3_SYMBOLS
            ):
                if receipt["status"] in ("partial_output", "unavailable"):
                    raise funds.refusal(receipt["warnings"])
                _require(receipt["status"] == "conditional")
                return receipt
            _require(
                grid
                or (v3 and symbol in funds.V3_SYMBOLS)
                or (
                    not v3
                    and not grid
                    and not is_reference
                    and product == "etf"
                    and symbol not in funds.V3_SYMBOLS
                ),
                "product_unsupported",
            )
        _require(receipt["status"] in ("ok", "unvalued"))
        return receipt
    except Rejected as exc:
        if str(exc) != "invalid_package":
            raise
    except (TypeError, ValueError, KeyError, RecursionError):
        pass
    raise Rejected("invalid_receipt", "calculation")


def _positive(value: object) -> bool:
    return type(value) in (int, float) and value > 0 and math.isfinite(value)


def _verify_raw(env: dict, raw: dict) -> None:
    stock, target = env["stock"], raw["target"]
    identity = resolve(env["symbol"])
    metrics = raw["target_metrics"]
    _require(raw["engine_version"] == env["producer_version"], "version_mismatch")
    _require(
        not raw.get("etf_metrics")
        and raw["driver_model"]["profile"] not in ("etf", "reit"),
        "product_unsupported",
    )
    _require(
        env["symbol"] == target["company"] == metrics["key"]
        and env["name"] == target["name"]
        and metrics["market"] == identity["market"]
        and env["currency"]
        == target["price_currency"]
        == identity["currency"]
        == metrics["price_currency"]
        and stock["financial_currency"]
        == target["financial_currency"]
        == metrics["currency"],
        "identity_mismatch",
    )
    _require(
        env["quote_as_of"] == target["current_price_date"]
        and env["price"] == target["current_price"]
    )
    _require(env["hurdles"] == raw["hurdles"])
    _require(
        all(
            stock[k] == raw[k]
            for k in (
                "generated_at",
                "forecast_years",
                "valuation_basis",
                "risks",
                "model_failure",
            )
        )
    )
    model = stock.get("model_version")
    _require(
        stock["value_kind"] == raw["charts"]["semantics"]["value_kind"]
        and stock["profile"] == raw["driver_model"]["profile"]
        and (model is None or has_identifier(model))
        and model == raw.get("workbench", {}).get("recipe", {}).get("model_version")
    )
    for key in ("tsr", "price_return", "dividend_contribution"):
        _require(stock.get(key) == metrics.get(key))
    for key, original, fields in (
        (
            "sources",
            "cache_manifest",
            ("url", "retrieved_at", "sha256", "stale", "refresh_failed"),
        ),
        ("caveats", "caveats", ("code", "severity", "user_text")),
    ):
        _require(
            env[key]
            == [{k: row[k] for k in fields if k in row} for row in raw[original]]
        )
    grid = {Decimal(str(x)) for x in env["hurdles"]["grid"]}
    _require(len(grid) == len(env["hurdles"]["grid"]))
    _require(stock["scenarios"].keys() == raw["valuations"].keys())
    fx = stock["fx_current"]
    _require(fx == target["fx_current"])
    for name, row in stock["scenarios"].items():
        original = raw["valuations"][name]
        _require(all(original[k] == v for k, v in row.items()))
        _require(
            all(
                original[k] == target[k]
                for k in (
                    "price_currency",
                    "financial_currency",
                    "fx_current",
                    "current_price",
                    "current_price_fin",
                )
            )
        )
        rates = raw["currency_basis"]["cny_per_unit"]
        _require(
            _positive(fx)
            and _positive(rates[env["currency"]])
            and _positive(rates[stock["financial_currency"]])
            and fx == rates[env["currency"]] / rates[stock["financial_currency"]]
            and (
                env["price"] is None or target["current_price_fin"] == env["price"] * fx
            )
        )
        quoted = {Decimal(k): v for k, v in row["hurdle_prices_quote"].items()}
        fin = {Decimal(k): v for k, v in original["hurdle_prices"].items()}
        _require(
            len(quoted) == len(row["hurdle_prices_quote"])
            and len(fin) == len(original["hurdle_prices"])
            and quoted.keys() <= grid
            and fin.keys() <= grid,
            "invalid_hurdles",
        )
        for rate, value in quoted.items():
            if value is not None:
                _require(value == fin[rate] / fx)
        for role in ("buy", "sell", "sensitivity"):
            rate = Decimal(str(env["hurdles"][role]))
            _require(rate in grid and row[role + "_price_quote"] == quoted.get(rate))


def _admit(env: dict, raw: dict, now: datetime) -> list[str]:
    """Keep published refusals inspectable. Never reuse stale or unverifiable inputs."""
    stock, target = env["stock"], raw["target"]
    today = now.astimezone(ZoneInfo("Asia/Shanghai")).date()
    _require(date.fromisoformat(stock["generated_at"]) <= today, "stale_source")
    refused = "base" not in stock["scenarios"]
    code = resolve(env["symbol"])["quote_code"]
    try:
        session = resolve_market_data_cutoff(code, date.max, as_of=now)
        if not refused and env["price"] is None:
            _require(
                env["quote_as_of"] is None
                and target["current_price_fin"] is None
                and any(
                    c["code"] == "AH_UNPRICED"
                    and c["original_input"] == env["symbol"]
                    and c["as_of"] == session.effective_end.isoformat()
                    and c["action"] == "omit_comparison"
                    for c in raw["caveats"]
                )
                and all(
                    v["zone"] == "unknown"
                    and v["distance"] is None
                    and v["current_irr"] is v["implied_discount_rate"] is None
                    for v in raw["valuations"].values()
                ),
                "stale_source",
            )
        elif not refused or env["quote_as_of"] is not None:
            _require(
                env["quote_as_of"] == session.effective_end.isoformat()
                and _positive(env["price"])
                and env["quote_as_of"] <= stock["generated_at"],
                "stale_source",
            )
        _require(bool(env["sources"]), "stale_source")
        for row in env["sources"]:
            stamp = datetime.fromisoformat(row["retrieved_at"].replace("Z", "+00:00"))
            _require(
                stamp <= now
                and row["sha256"]
                and row["stale"] is False
                and not row.get("refresh_failed"),
                "stale_source",
            )
        if refused:
            return ["unvalued", *stock["model_failure"]]
        for rows, key in (
            (target["years"], "filing_date"),
            (target.get("interim_balances", []), "filed"),
        ):
            if not rows:
                continue
            latest = max(rows, key=lambda row: row["period_end"])
            if not latest.get(key):
                period = date.fromisoformat(latest["period_end"])
                annual = key == "filing_date"
                label = "年报" if annual else "中期财报"
                hk = (target.get("source_notes") or {}).get("provider")
                detail = (
                    "东方财富三表缺披露日，未取得可唯一匹配的港交所年报公告。"
                    if annual and hk == "eastmoney_hk_statements"
                    else "缺少披露日。"
                )
                raise Rejected(
                    "stale_source",
                    message=f"{period} {label}未通过核验。{detail}本次未发布估值。",
                )
            for row in rows:
                if row.get(key):
                    _require(
                        date.fromisoformat(row["period_end"])
                        <= date.fromisoformat(row[key])
                        <= today,
                        "stale_source",
                    )
        _require(
            bool(target["years"] or target.get("interim_balances")), "stale_source"
        )
        basis = target["share_basis"]
        _require(
            date.fromisoformat(basis["as_of"]) <= today
            and _positive(target["valuation_shares"])
            and basis["selected_value"] == target["valuation_shares"]
            and target["share_source"],
            "stale_source",
        )
    except Rejected:
        raise
    except (KeyError, ValueError, TypeError, AttributeError):
        raise Rejected("stale_source") from None
    gaps = []
    if (
        stock["valuation_basis"] in ("unavailable", "growth_unmodelled")
        or stock["value_kind"] == "unavailable"
        or raw["quality"]["status"] == "stopped"
        or not raw["charts"]["semantics"].get("comparable")
    ):
        gaps.append("not_comparable")
    for name, v in raw["valuations"].items():
        if v.get("share_sensitivity", {}).get("status") in (
            "sensitive",
            "unavailable",
        ) or (v["terminal_mode"] == "coal_finite" and v["cash_flow_basis"] == "dps"):
            gaps.append(name + ":not_comparable")
    return gaps


def _check_cached_sources(cache: Path, manifest: list) -> None:
    """Compare source hashes without fetching or enumerating unrelated sources."""
    seen = {}
    for row in manifest:
        key = (
            row["url"]
            + "?"
            + json.dumps(row.get("params") or {}, sort_keys=True, ensure_ascii=False)
        )
        digest = hashlib.sha256(key.encode()).hexdigest()[:24]
        if row.get("response_type") == "text":
            digest += "-text"
        _require(seen.setdefault(digest, row["sha256"]) == row["sha256"], "stale_source")
        path = cache / (digest + ".cache.json")
        if path.is_file():
            _require(not path.is_symlink(), "invalid_package")
            meta = json.loads(path.read_bytes())["meta"]
            _require(meta["sha256"] == row["sha256"], "stale_source")


def read_package(
    folder: Path,
    receipt: dict,
    now: datetime,
    digest: str | None = None,
    *,
    cache: Path | None = None,
    report_inputs: dict | None = None,
    profile: dict | None = None,
) -> tuple[dict, str, list]:
    try:
        _require(now.utcoffset() is not None, "stale_source")
        if profile is not None:
            profiles.validate_profile(profile, receipt["symbol"])
        read_receipt(
            0,
            json.dumps(receipt, allow_nan=False).encode(),
            receipt["symbol"],
            profile_hash=profiles.digest(profile) if profile is not None else None,
        )
        _require(not folder.is_symlink() and folder.resolve() == folder.absolute())
        _require({p.name for p in folder.iterdir()} == set(ARTIFACTS.values()))
        files = {}
        for key, name in ARTIFACTS.items():
            path = folder / name
            _require(
                path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1
            )
            files[key] = path.read_bytes()
        actual = hashlib.sha256(files["envelope"]).hexdigest()
        _require(digest is None or digest == actual, "hash_mismatch")
        _require(receipt.get("envelope_sha256", actual) == actual, "hash_mismatch")
        env = decode_object(files["envelope"])
        _require(env["product"] == receipt["product"], "product_unsupported")
        is_fund = env["product"] in funds.PRODUCTS
        is_reference = not is_fund and receipt.get("reference") is True
        expected = profiles.EXPORT if profile is not None else "xborder.export/1"
        if is_fund:
            expected = receipt.get("schema", expected)
        _require(
            env["schema"] == (reference.SCHEMA if is_reference else expected)
            and env["producer_version"] == receipt["producer_version"],
            "version_mismatch",
        )
        _require(env["symbol"] == receipt["symbol"], "identity_mismatch")
        if expected == funds.GRID:
            _require(receipt.get("envelope_sha256") == actual, "hash_mismatch")
            _require(env["reference"] is False and env["product"] == "etf")
        elif expected == funds.SCHEMA:
            _require(funds.VALIDATOR.is_valid(env))
            _require(receipt["reference"] is env["reference"])
        elif is_reference:
            _require(reference.VALIDATOR.is_valid(env))
        elif profile is not None:
            _require(profiles.EXPORT_VALIDATOR.is_valid(env), "override_not_applied")
        else:
            _require(_EXPORT.is_valid(env))
        _require(
            is_reference
            or is_fund
            or receipt["status"]
            == ("ok" if "base" in env["stock"]["scenarios"] else "unvalued")
        )
        for key in ("markdown", "raw"):
            artifact = env["artifacts"][key]
            _require(artifact["path"] == ARTIFACTS[key])
            _require(
                hashlib.sha256(files[key]).hexdigest() == artifact["sha256"],
                "hash_mismatch",
            )
        markdown = files["markdown"].decode("utf-8")
        _require(bool(markdown.strip()))
        raw = decode_object(files["raw"])
        if "caveats" in receipt:
            _require(
                receipt["caveats"] == [
                    n for n in raw["caveats"] if n["code"] in ("AH_SOURCE", "AH_SKIP")
                ]
            )
        if is_fund:
            fund = funds.verify(env, raw, markdown, now)
            if cache is not None:
                _check_cached_sources(cache, raw.get("cache_manifest", []))
            if report_inputs is not None:
                report_inputs["fund"] = fund
            gaps = []
        elif is_reference:
            reference.verify(env, raw, markdown, now)
            gaps = []
        else:
            _verify_raw(env, raw)
            if profile is not None:
                verify_audit(profile, receipt, env, raw)
            else:
                _require("profile_audit" not in raw, "profile_mismatch")
            if cache is not None:
                _check_cached_sources(cache, raw["cache_manifest"])
            gaps = _admit(env, raw, now)
        if report_inputs is not None:
            # Share the exact bytes validated above, never reopen a mutable path.
            report_inputs.update(envelope=env, bundle=raw, markdown=markdown)
        return env, actual, gaps
    except Rejected:
        raise
    except (
        OSError,
        ValueError,
        ArithmeticError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        RecursionError,
    ):
        raise Rejected("invalid_package") from None
