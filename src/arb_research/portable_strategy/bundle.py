"""Strict data-only strategy bundles shared by paper and live applications.

Hashes check integrity and runtime compatibility; they are not signatures. This
module deliberately imports no paper engine, network client or research package.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re


SCHEMA_VERSION = API_VERSION = FEATURE_SCHEMA_VERSION = 1
RUNTIME_VERSION = "1.0.0"
MAX_BUNDLE_BYTES = 256 * 1024
HASHED_RUNTIME_FILES = ("__init__.py", "candles.py", "features.py", "liquidity.py", "runtime.py", "signals.py", "bundle.py")
MODES = frozenset({"S1", "F", "P", "C", "D1", "S3", "S13", "A5", "A6", "A7", "window", "engulfing"})
TRENDS = {(tf, 14, factor) for tf in (1, 5, 15) for factor in (1.5, 2., 3.)} | {(1, 10, 3.)}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
SPEC_FIELDS = frozenset({"id", "name", "mode", "minRemaining", "maxRemaining", "askMin", "askMax",
                         "strictCap", "lagMs", "timeframe", "period", "factor", "emaMinutes", "gapReset"})
DISPLAY_FIELDS = frozenset({"classification", "historical", "study", "variant", "group", "rule", "baseStrategyId"})
TOP_FIELDS = frozenset({"schemaVersion", "packageType", "createdAt", "runtime", "strategy", "sizing",
                        "requiredData", "executionReference", "provenance", "definitionHash", "contentHash"})
EXECUTION_REFERENCE = dict(model="full-budget-delay300-age2000-fee0.07-v1", orderDelayMs=300,
                           maxAgeMs=2000, feeRate="0.07", fullBudget=True, settlementHoldSeconds=60)


class BundleValidationError(ValueError):
    """An unsupported, corrupt or incompatible strategy package."""


def canonical_json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _digest(value) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def runtime_descriptor() -> dict:
    """Fingerprint the exact trusted files copied into each standalone build."""
    digest = hashlib.sha256()
    for name in HASHED_RUNTIME_FILES:
        content = Path(__file__).with_name(name).read_bytes()
        digest.update(name.encode("ascii") + b"\0" + str(len(content)).encode("ascii") + b"\0" + content)
    return dict(family="inventory", apiVersion=API_VERSION, version=RUNTIME_VERSION, sourceHash=digest.hexdigest())


def _object(value, fields, label):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise BundleValidationError(f"{label}字段不完整或含未知字段")
    return value


def _identifier(value, label):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise BundleValidationError(f"{label}需要1至64位字母、数字、下划线或短横线")


def _hash(value, label):
    if not isinstance(value, str) or not SHA256.fullmatch(value):
        raise BundleValidationError(f"{label}不是有效SHA-256")


def _number(value, label):
    try:
        valid = not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
    except OverflowError:
        valid = False
    if not valid:
        raise BundleValidationError(f"{label}必须为有限数值")


def validate_spec(spec: dict) -> dict:
    """Accept only parameters actually implemented by the shared runtime."""
    if not isinstance(spec, dict) or not isinstance(spec.get("mode"), str) or spec["mode"] not in MODES:
        raise BundleValidationError("尚未适配该策略模板")
    extra = {"threshold", "horizon", "reverse"} if spec["mode"] in {"window", "engulfing"} else set()
    _object(spec, SPEC_FIELDS | extra, "策略运行参数")
    _identifier(spec["id"], "策略ID")
    if not isinstance(spec["name"], str) or not 1 <= len(spec["name"]) <= 160:
        raise BundleValidationError("策略名称需要1至160个字符")
    for field in ("minRemaining", "maxRemaining", "lagMs", "timeframe", "period"):
        if type(spec[field]) is not int:
            raise BundleValidationError(f"{field}需要整数")
    if not 0 <= spec["minRemaining"] <= spec["maxRemaining"] <= 300 or not 0 <= spec["lagMs"] <= 60_000:
        raise BundleValidationError("剩余时间或收盘延迟超出支持范围")
    for field in ("strictCap", "gapReset"):
        if type(spec[field]) is not bool:
            raise BundleValidationError(f"{field}需要布尔值")
    for field in ("askMin", "askMax", "factor"):
        _number(spec[field], field)
    if not 0 <= spec["askMin"] <= .5 or spec["askMax"] != .5:
        raise BundleValidationError("入场卖一下限需要0至0.50，上限当前只支持0.50")
    if (spec["timeframe"], spec["period"], spec["factor"]) not in TRENDS:
        raise BundleValidationError("尚无共享实时指标支持该周期/ATR参数")
    if spec["mode"] == "C" and (1, spec["period"], spec["factor"]) not in TRENDS:
        raise BundleValidationError("缺少所需1分钟ATR指标")
    ema = spec["emaMinutes"]
    if ema is not None and (type(ema) is not int or ema not in {15, 60}):
        raise BundleValidationError("EMA过滤只支持15或60分钟")
    if extra:
        if ema is not None:
            raise BundleValidationError("连续局数/吞没模板不支持EMA过滤")
        if type(spec["reverse"]) is not bool:
            raise BundleValidationError("reverse需要布尔值")
        horizon = spec["horizon"]
        if horizon is not None and (type(horizon) is not int or not 0 <= horizon <= 20):
            raise BundleValidationError("跟随窗口需要0至20的整数或null")
        if spec["mode"] == "window":
            if type(spec["threshold"]) is not int or not 1 <= spec["threshold"] <= 7:
                raise BundleValidationError("共享运行核心当前仅支持连续1至7局，8至20局尚未适配")
        elif spec["threshold"] is not None or spec["reverse"] or horizon is None or horizon < 1:
            raise BundleValidationError("吞没模板需要threshold=null、reverse=false、horizon=1至20")
    return deepcopy(spec)


def required_data(spec: dict) -> dict:
    feeds = {"polymarket_book", "polymarket_settlement", "clock_sync", "binance_closed_klines"}
    if spec["mode"] in {"D1", "S3", "S13", "A5", "A6", "A7"}:
        feeds.add("binance_spot")
    return dict(marketDurationSeconds=300, featureSchemaVersion=FEATURE_SCHEMA_VERSION, feeds=sorted(feeds))


def sizing_definition(sizing: str) -> dict:
    if not isinstance(sizing, str) or sizing not in {"fixed", "martin11"}:
        raise BundleValidationError("资金模型仅支持fixed或martin11")
    return dict(mode=sizing, baseAmount="1", maxLevels=11 if sizing == "martin11" else 1,
                multiplier="2" if sizing == "martin11" else "1")


def build_bundle(spec: dict, *, source: str, account_id: str, registry_fingerprint: str,
                 definition_version: str, sizing: str = "fixed", created_at: str | None = None) -> dict:
    """Export one server-owned definition; never copy account or history fields."""
    if not isinstance(spec, dict):
        raise BundleValidationError("缺少策略定义")
    fields = SPEC_FIELDS | ({"threshold", "horizon", "reverse"} if spec.get("mode") in {"window", "engulfing"} else set())
    if set(spec) - fields - DISPLAY_FIELDS:
        raise BundleValidationError("原规则含未适配字段，不能静默丢弃后导出")
    definition = validate_spec({key: deepcopy(spec[key]) for key in fields if key in spec})
    result = dict(schemaVersion=SCHEMA_VERSION, packageType="arbitrage.strategy",
                  createdAt=created_at or datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                  runtime=runtime_descriptor(),
                  strategy=dict(id=definition["id"], name=definition["name"], definitionVersion=definition_version,
                                definition=definition),
                  sizing=sizing_definition(sizing), requiredData=required_data(definition),
                  executionReference=deepcopy(EXECUTION_REFERENCE),
                  provenance=dict(source=source, accountId=account_id, registryFingerprint=registry_fingerprint))
    result["definitionHash"] = _digest({key: result[key] for key in ("runtime", "strategy", "sizing")})
    result["contentHash"] = _digest(result)
    return validate_bundle(result)


def validate_bundle(bundle: dict) -> dict:
    """Validate schema, every runtime boundary, both hashes and local core version."""
    try:
        encoded = canonical_json(bundle)
    except (ValueError, TypeError, RecursionError, UnicodeError) as exc:
        raise BundleValidationError("策略包必须是有限数值的有效JSON") from exc
    if len(encoded) > MAX_BUNDLE_BYTES:
        raise BundleValidationError("策略包不能超过256KiB")
    _object(bundle, TOP_FIELDS, "策略包")
    if type(bundle["schemaVersion"]) is not int or bundle["schemaVersion"] != SCHEMA_VERSION or bundle["packageType"] != "arbitrage.strategy":
        raise BundleValidationError("不支持该策略包版本或类型")
    runtime = _object(bundle["runtime"], {"family", "apiVersion", "version", "sourceHash"}, "运行核心")
    if type(runtime["apiVersion"]) is not int or runtime != runtime_descriptor():
        raise BundleValidationError("策略运行核心版本或源码哈希不兼容，请使用配套版本")
    created = bundle["createdAt"]
    try:
        if not isinstance(created, str) or len(created) > 40:
            raise ValueError()
        stamp = datetime.fromisoformat(created.replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.utcoffset().total_seconds() != 0:
            raise ValueError()
    except ValueError as exc:
        raise BundleValidationError("createdAt需要UTC ISO时间") from exc
    strategy = _object(bundle["strategy"], {"id", "name", "definitionVersion", "definition"}, "策略")
    _identifier(strategy["definitionVersion"], "规则版本")
    spec = validate_spec(strategy["definition"])
    if strategy["id"] != spec["id"] or strategy["name"] != spec["name"]:
        raise BundleValidationError("策略名称/ID与运行参数不一致")
    sizing = _object(bundle["sizing"], {"mode", "baseAmount", "maxLevels", "multiplier"}, "资金模型")
    if not isinstance(sizing["mode"], str) or type(sizing["maxLevels"]) is not int or sizing != sizing_definition(sizing["mode"]):
        raise BundleValidationError("资金模型不兼容；改金额需独立运行配置")
    if canonical_json(bundle["requiredData"]) != canonical_json(required_data(spec)):
        raise BundleValidationError("行情依赖与策略规则不一致")
    if canonical_json(bundle["executionReference"]) != canonical_json(EXECUTION_REFERENCE):
        raise BundleValidationError("纸上执行模型参考不一致")
    provenance = _object(bundle["provenance"], {"source", "accountId", "registryFingerprint"}, "导出来源")
    _identifier(provenance["source"], "来源ID")
    if provenance["source"] in {"legacy", "existing-legacy", "existing-inventory"}:
        raise BundleValidationError("旧六组/旧引擎尚未适配策略包")
    if not isinstance(provenance["accountId"], str) or not 1 <= len(provenance["accountId"]) <= 200:
        raise BundleValidationError("账户来源ID无效")
    _hash(provenance["registryFingerprint"], "原账本指纹")
    for key in ("definitionHash", "contentHash"):
        _hash(bundle[key], key)
    if bundle["definitionHash"] != _digest({key: bundle[key] for key in ("runtime", "strategy", "sizing")}):
        raise BundleValidationError("策略参数哈希不匹配，文件可能已被改动")
    if bundle["contentHash"] != _digest({key: value for key, value in bundle.items() if key != "contentHash"}):
        raise BundleValidationError("策略包内容哈希不匹配，文件可能已被改动")
    return deepcopy(bundle)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BundleValidationError(f"JSON不允许重复字段：{key}")
        result[key] = value
    return result


def load_bundle(raw: bytes | str) -> dict:
    """Parse bounded UTF-8 data, rejecting duplicate keys and non-JSON numbers."""
    try:
        if not isinstance(raw, (bytes, str)):
            raise BundleValidationError("策略包输入需要UTF-8文本")
        encoded = raw.encode("utf-8") if isinstance(raw, str) else raw
        if len(encoded) > MAX_BUNDLE_BYTES:
            raise BundleValidationError("策略包不能超过256KiB")
        def invalid_number(value):
            raise BundleValidationError(f"JSON不允许{value}")
        parsed = json.loads(encoded.decode("utf-8"), object_pairs_hook=_unique_pairs,
                            parse_constant=invalid_number)
        return validate_bundle(parsed)
    except BundleValidationError:
        raise
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise BundleValidationError("策略包不是有效UTF-8 JSON") from exc
