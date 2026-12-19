"""Data-only T121 exports and strict two-family import, without changing inventory v1."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

from . import bundle as inventory
from .bundle import BundleValidationError, MAX_BUNDLE_BYTES, canonical_json
from .t121_catalog import FINGERPRINT, ROWS

BATCH = 't121-v1'
HASHED_RUNTIME_FILES = inventory.HASHED_RUNTIME_FILES + ('t121.py', 't121_catalog.py', 't121_bundle.py')


def runtime_descriptor():
    digest = hashlib.sha256()
    for name in HASHED_RUNTIME_FILES:
        content = Path(__file__).with_name(name).read_bytes()
        digest.update(name.encode('ascii') + b'\0' + str(len(content)).encode('ascii') + b'\0' + content)
    return dict(family='t121', apiVersion=1, version='1.0.0', sourceHash=digest.hexdigest())


def _index():
    rows = {}
    for params, versions in ROWS:
        group = str(min(signal for signal, _, _ in versions))
        for signal, action, h in versions:
            uid = f'T121_S{signal}_H{h}'
            if uid in rows:
                raise BundleValidationError('T121 白名单 ID 重复')
            rows[uid] = (signal, group, params, action, h)
    if len(rows) != 937 or len(ROWS) != 392:
        raise BundleValidationError('T121 白名单不完整')
    return rows


_INDEX = _index()


def definition(strategy_id):
    if not isinstance(strategy_id, str) or strategy_id not in _INDEX:
        raise BundleValidationError('T121 策略版本不在冻结清单中')
    signal, group, params, action, h = _INDEX[strategy_id]
    name = ' · '.join(x for x in params if x not in ('全部', '无', '不限'))
    return dict(id=strategy_id, name=name, mode='t121', signal=signal, group=group, params=list(params),
                action=action, horizon=h, minRemaining=60, maxRemaining=300, askMin=0, askMax=0.5,
                strictCap=True, lagMs=1000, gapReset=True)


def required_data():
    return dict(marketDurationSeconds=300, featureSchemaVersion=1,
                feeds=['binance_closed_klines', 'clock_sync', 'polymarket_book', 'polymarket_settlement'],
                klines=dict(symbol='BTCUSDT', intervalSeconds=60, count=105, volumeUnit='BTC'))


def _created(value):
    try:
        if not isinstance(value, str) or len(value) > 40 or not value.isascii():
            raise ValueError()
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if not stamp.tzinfo or stamp.utcoffset().total_seconds() != 0:
            raise ValueError()
    except ValueError as exc:
        raise BundleValidationError('createdAt需要UTC ISO时间') from exc
    return value


def build_bundle(strategy_id, *, created_at=None):
    spec = definition(strategy_id)
    if created_at is None:
        created_at = datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
    result = dict(schemaVersion=1, packageType='arbitrage.strategy', createdAt=_created(created_at),
                  runtime=runtime_descriptor(),
                  strategy=dict(id=strategy_id, name=spec['name'], definitionVersion=BATCH, definition=spec),
                  sizing=inventory.sizing_definition('martin11'), requiredData=required_data(),
                  executionReference=dict(inventory.EXECUTION_REFERENCE),
                  provenance=dict(source=BATCH, accountId=f'paper-batch-v1:{BATCH}:{strategy_id}:martin11',
                                  registryFingerprint=FINGERPRINT))
    result['definitionHash'] = inventory._digest({k: result[k] for k in ('runtime', 'strategy', 'sizing')})
    result['contentHash'] = inventory._digest(result)
    return result


def validate_bundle(bundle):
    """Rebuild T121 from the trusted ID, not user-supplied parameters or recomputed hashes."""
    try:
        encoded = canonical_json(bundle)
        if len(encoded) > MAX_BUNDLE_BYTES:
            raise BundleValidationError('策略包不能超过256KiB')
        if not isinstance(bundle, dict) or not isinstance(bundle.get('runtime'), dict):
            raise BundleValidationError('缺少策略运行核心')
        family = bundle['runtime'].get('family')
        if family == 'inventory':
            return inventory.validate_bundle(bundle)
        if family != 't121':
            raise BundleValidationError('不支持该策略运行核心')
        strategy = bundle.get('strategy')
        if not isinstance(strategy, dict):
            raise BundleValidationError('策略字段无效')
        expected = build_bundle(strategy.get('id'), created_at=_created(bundle.get('createdAt')))
        if canonical_json(bundle['runtime']) != canonical_json(expected['runtime']):
            raise BundleValidationError('T121 运行核心版本或源码哈希不兼容，请使用配套版本')
        # Comparing canonical bytes also distinguishes 1 from true, and rejects
        # extraneous fields including orders, account state and dynamic code.
        if encoded != canonical_json(expected):
            raise BundleValidationError('T121 规则、来源、资金模型或哈希与冻结版本不符')
        return expected
    except BundleValidationError:
        raise
    except (ValueError, TypeError, RecursionError, OverflowError, UnicodeError) as exc:
        raise BundleValidationError('策略包必须是有限数值的有效JSON') from exc


def load_bundle(raw):
    """Bound input before parsing or selecting the validator. Never import from a package."""
    if not isinstance(raw, (bytes, str)) or len(raw) > MAX_BUNDLE_BYTES:
        raise BundleValidationError('策略包需要不超过256KiB的UTF-8文本')
    try:
        encoded = raw.encode('utf-8') if isinstance(raw, str) else raw
        if len(encoded) > MAX_BUNDLE_BYTES:
            raise BundleValidationError('策略包不能超过256KiB')
        obj = json.loads(encoded.decode('utf-8'), object_pairs_hook=inventory._unique_pairs)
    except (ValueError, RecursionError, UnicodeError) as exc:
        raise BundleValidationError('策略包不是有效的无重复字段UTF-8 JSON') from exc
    return validate_bundle(obj)
