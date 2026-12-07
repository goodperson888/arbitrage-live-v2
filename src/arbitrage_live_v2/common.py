from __future__ import annotations

import hashlib
import json
import re
import time
from decimal import Decimal, InvalidOperation


class Rejected(ValueError):
    """An operator-readable validation or execution gate."""


def now_us() -> int:
    return time.time_ns() // 1000


def canonical(value) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def digest(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def strict_json(raw: bytes, limit: int = 262144):
    if len(raw) > limit:
        raise Rejected(f"JSON 超过 {limit} 字节上限")

    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise Rejected(f"JSON 存在重复字段：{key[:60]}")
            value[key] = item
        return value

    def invalid(_):
        raise Rejected("JSON 不允许 NaN 或 Infinity")

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=invalid)
    except (ValueError, UnicodeError, RecursionError) as exc:
        if isinstance(exc, Rejected):
            raise
        raise Rejected("文件必须是严格 UTF-8 JSON") from None


def dec(value, *, minimum=None, maximum=None) -> Decimal:
    try:
        if isinstance(value, bool):
            raise InvalidOperation
        result = Decimal(str(value))
        if not result.is_finite():
            raise InvalidOperation
        if minimum is not None and result < Decimal(str(minimum)):
            raise InvalidOperation
        if maximum is not None and result > Decimal(str(maximum)):
            raise InvalidOperation
        return result
    except (InvalidOperation, ValueError, TypeError):
        raise Rejected("金额或数值超出允许范围") from None


def safe_error(exc: BaseException) -> str:
    # Provider exceptions may contain a complete signed request or authentication headers.
    # Never persist arbitrary exception text across the credential boundary.
    if isinstance(exc, Rejected):
        return str(exc)[:240]
    return f"{type(exc).__name__}；详情未写入日志，请检查连接和配置"


SECRET_KEYS = re.compile(r"private|secret|passphrase|signature|authorization|api.?key", re.I)


def reject_secrets(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if SECRET_KEYS.search(str(key)):
                raise Rejected("策略包不得含凭据或签名")
            reject_secrets(item)
    elif isinstance(value, list):
        for item in value:
            reject_secrets(item)
