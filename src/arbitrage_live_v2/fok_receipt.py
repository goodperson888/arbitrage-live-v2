"""Capture a bounded, redacted /order response before SDK 0.22 discards fields."""
from contextlib import contextmanager
from contextvars import ContextVar
import re

from .common import Rejected, strict_json

MESSAGE = "order couldn't be fully filled. FOK orders are fully filled or killed."
CONFIRMATION = '确认平台无此单成交或扣款，复核历史FOK拒单'
OLD_AMBIGUOUS = 'FOK拒单回执不完整或存在冲突，保持UNKNOWN，禁止自动重试'
REVIEW = '确认原账户无此试单成交和扣款，复核旧版试单'
VERSION = 4
POST_ONLY = 'post-only mode: only post-only orders and cancels are allowed'
POST_CODE = 'post_only_mode'
POST_LABEL = '平台暂时只允许挂单和撤单，FOK 主动买入被拒绝，零成交'
POST_REVIEW = '确认原账户无此单成交和扣款，复核旧版503'
# Display only known public venue phrases verbatim. This list does not authorize a release.
PUBLIC_ERRORS = {
    POST_CODE: POST_ONLY,
    'market_not_ready': 'the market is not yet ready to process new orders',
    'invalid_nonce': 'invalid nonce', 'invalid_expiration': 'invalid expiration',
    'post_only_would_cross': 'invalid post-only order: order crosses book',
    'fak_not_filled': 'no orders found to match with FAK order. FAK orders are partially filled or killed if no match is found.',
}
_capture = ContextVar('fok_receipt', default=None)
CODES = ('fok_not_filled', 'FOK_ORDER_NOT_FILLED_ERROR', 'FOK_ORDER_NOT_FILLED')
IDS = ('orderID', 'orderId', 'order_id')
LISTS = ('tradeIDs', 'transactionsHashes', 'transactionHashes', 'tradeIds')
AMOUNTS = ('makingAmount', 'takingAmount')
FIELDS = (*IDS, *LISTS, *AMOUNTS, 'code', 'error', 'errorMsg', 'success', 'status')
EXTRA_NAMES = ('message', 'reason', 'errorCode', 'details', 'data', 'statusCode', 'requestId', 'orderHash',
               'filled', 'filledAmount', 'matched', 'sizeMatched', 'remaining', 'timestamp', 'errors')
SHAPES = ('null', 'true', 'false', 'number', 'empty string', 'string', 'empty array', 'array', 'object')
LABELS = {
    POST_CODE: POST_LABEL,
    'fok_with_id': 'HTTP 400 明确 FOK 未整单成交，附拒单编号',
    'http_400': 'HTTP 400 明确 FOK 未整单成交', 'structured': '平台明确返回 FOK 未整单成交',
    'conflict': '存在订单标识、成交信息或非空状态，不能直接确认零成交',
    'extra': '含有未识别字段或错误码，无法确认零成交', 'other': '未识别的订单回执',
    'invalid': '回执不是完整、无重复字段的 JSON', 'oversize': '回执超过诊断长度上限',
    'unsupported': 'HTTP 状态或响应格式不符合拒单规则', 'missing': '未捕获可核验的订单回执',
    'multiple': '捕获多次订单响应，不能认定单次拒单', 'mismatch': 'SDK 与回执证据未能相互核实',
    'timeout': '发送请求超时，结果未确认', 'incomplete': 'FOK 响应缺少必要的拒单字段',
    'minimum': '平台拒绝低于最低金额的买单', 'sdk_rejected': '平台返回明确的订单拒绝或取消状态',
}


class _Capture(list):
    # Keep the reference separate from the redacted list and from accepted orders.
    rejection_id = None


@contextmanager
def capture():
    seen = _Capture()
    token = _capture.set(seen)
    try:
        yield seen
    finally:
        _capture.reset(token)


def _zero(value):
    return isinstance(value, str) and bool(re.fullmatch(r'0(?:\.0{1,12})?', value))


def _shape(value):
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, str):
        return 'string' if value else 'empty string'
    if isinstance(value, list):
        return 'array' if value else 'empty array'
    return 'object' if isinstance(value, dict) else 'number'


# Only recognizable venue terms survive unknown free text. Never retain identifiers.
_WORDS = frozenset((
    'order orders size minimum maximum min max invalid amount amounts price tick precision '
    'market marketable buy sell token asset shares fee rate limit balance allowance insufficient '
    'not enough matched unmatched fill filled fully partial partially maker taker failed failure '
    'fok fak error rejected delayed duplicate pending killed expired unsupported unavailable '
    'liquidity book exceeded restricted disabled trading ready request timeout server '
    'bad gateway upstream service connection timed out temporarily internal forbidden '
    'required nonce expiration region access denied network response '
    'too many requests blocked cancelled canceled no match price smaller larger less greater '
    'than is for the an and a or has must be have decimals places accuracy at most'
).split())


def _message(value):
    if value == MESSAGE or value in PUBLIC_ERRORS.values():
        return value
    if not isinstance(value, str):
        return '[已隐藏]'
    if value == 'Order canceled at placement' or re.fullmatch(
            r'minimum market buy amount is \$[0-9]{1,6}(?:\.[0-9]{1,6})?', value):
        return value
    words = []
    for token in value[:4096].split()[:32]:
        word = token.lower().strip('.,:;!?"{}[]')
        if word in _WORDS:
            words.append(word)
        elif not words or words[-1] != '[已隐藏]':
            words.append('[已隐藏]')
    return ' '.join(words) or '[已隐藏]'


def _safe_value(key, value):
    # Never echo identifiers, credentials, unknown free text, nested objects or request data.
    if value is None or value == '':
        return value
    if key in AMOUNTS and isinstance(value, str) and re.fullmatch(r'[0-9]{1,8}(?:\.[0-9]{1,8})?', value):
        return value
    if key == 'success' and type(value) is bool:
        return value
    if key in LISTS and value == []:
        return []
    if key in ('error', 'errorMsg', 'message', 'reason') and isinstance(value, str):
        if value == MESSAGE:
            return MESSAGE
        if re.fullmatch(r'invalid amount for a marketable BUY order \(\$[0-9]{1,6}(?:\.[0-9]{1,6})?\), min size: [0-9]{1,6}(?:\.[0-9]{1,6})?', value):
            return value
        return _message(value)
    if key == 'retry_after_seconds' and type(value) is int and 0 <= value <= 86400:
        return value
    if key in ('code', 'errorCode') and isinstance(value, str):
        if value in CODES or value in PUBLIC_ERRORS:
            return value
        return _message(value.replace('_', ' ').replace('-', ' '))
    if key == 'status' and value in ('matched','delayed','live','rejected','unmatched','canceled'):
        return value
    return '[已隐藏]'


def public(raw):
    """Apply the same allowlist on ingestion and when exporting stored diagnostics."""
    if not isinstance(raw, dict) or raw.get('version') not in (2, 3, VERSION):
        return None
    key = raw.get('reason')
    if not isinstance(key, str) or key not in LABELS:
        return None
    result = dict(version=raw['version'], reason=key, message=LABELS[key])
    for name, low, high in [('httpStatus',100,599), ('bytes',0,10**9), ('otherFields',0,4096), ('responses',0,100)]:
        if type(raw.get(name)) is int and low <= raw[name] <= high:
            result[name] = raw[name]
    if raw.get('format') in ('json','text','other'):
        result['format'] = raw['format']
    obj = raw.get('body')
    if isinstance(obj, dict):
        result['body'] = {k: _safe_value(k, obj[k]) for k in (*FIELDS, 'reason', 'message', 'errorCode', 'retry_after_seconds') if k in obj}
    elif isinstance(obj, str):
        result['body'] = _message(obj)
    extra = raw.get('extra')
    if isinstance(extra, list) and extra:
        result['extra'] = [dict(field=v['field'] if v.get('field') in EXTRA_NAMES else '[其他字段]', type=v['type'])
                           for v in extra[:12] if isinstance(v, dict) and v.get('type') in SHAPES]
    if raw.get('fokMessage') is True:
        result['fokMessage'] = True
    if raw.get('sdkMessage'):
        result['sdkMessage'] = _message(raw['sdkMessage'])
    if raw.get('hint'):
        result['hint'] = _message(raw['hint'])
    return result


def _hint(obj):
    # Keep short error hints from wrapped responses, never the nested payload.
    for key in ('error', 'errors', 'details', 'data'):
        value = obj.get(key)
        if isinstance(value, list) and value:
            value = value[0]
        if isinstance(value, dict):
            for name in ('message', 'errorMsg', 'reason', 'error'):
                if isinstance(value.get(name), str):
                    return _message(value[name])
        elif key != 'error' and isinstance(value, str):
            return _message(value)
    return None


def _classify(status, obj):
    if (status == 503 and obj.get('code') == POST_CODE and obj.get('error') == POST_ONLY
            and not set(obj) - {'code', 'error', 'retry_after_seconds'}):
        delay = obj.get('retry_after_seconds', 0)
        if type(delay) is int and 0 <= delay <= 86400:
            return POST_CODE
    if status not in (200, 400):
        return 'unsupported'
    # Only the exact two-field rejection observed on POST /order. Any extra
    # evidence (even an empty status) falls through to the conflict checks.
    if (status == 400 and set(obj) == {'error', 'orderID'} and obj['error'] == MESSAGE
            and isinstance(obj['orderID'], str) and re.fullmatch(r'0x[0-9a-fA-F]{64}', obj['orderID'])
            and int(obj['orderID'], 16) != 0):
        return 'fok_with_id'
    if (any(obj[k] != [] for k in LISTS if k in obj)
            or any(obj[k] != '' and not _zero(obj[k]) for k in AMOUNTS if k in obj)):
        return 'conflict'
    if MESSAGE not in (obj.get('error'), obj.get('errorMsg')):
        if obj.get('status') not in ('canceled', 'unmatched') and (
                any(obj[k] not in ('', None) for k in IDS if k in obj)
                or obj.get('status', '') != '' or obj.get('success', False) is not False):
            return 'conflict'
        return 'other'
    if (any(obj[k] not in ('', None) for k in IDS if k in obj)
            or obj.get('status', '') != '' or obj.get('success', False) is not False):
        return 'conflict'
    if (set(obj) - set(FIELDS) or obj.get('code') not in (None, '', *CODES)
            or any(obj[k] != MESSAGE for k in ('error', 'errorMsg') if k in obj)):
        return 'extra'
    if status == 400 and obj.get('error') == MESSAGE:
        return 'http_400'
    if status == 200 and obj.get('errorMsg') == MESSAGE and obj.get('success') is False and all(
            k in obj for k in ('orderID','status',*AMOUNTS)) and obj['orderID'] == '':
        return 'structured'
    return 'incomplete'


def _inspect(response, capture_state=None):
    status = response.status_code
    media = response.headers.get('content-type', '').partition(';')[0].strip().lower()
    fmt = {'application/json': 'json', 'text/plain': 'text'}.get(media, 'other')
    body = response.read()
    info = dict(version=VERSION, httpStatus=status, format=fmt, bytes=len(body), reason='unsupported')
    if len(body) > 4096:
        return dict(info, reason='oversize')
    if fmt == 'text' and body.strip() == MESSAGE.encode('ascii'):
        return dict(info, reason='http_400' if status == 400 else 'unsupported', body=MESSAGE, fokMessage=True)
    if fmt == 'text':
        return dict(info, body=_message(body.decode('utf-8', errors='replace')))
    if fmt != 'json':
        return dict(info, hint=_message(body.decode('utf-8', errors='replace')))
    try:
        obj = strict_json(body, limit=4096)
    except Rejected:
        return dict(info, reason='invalid', hint=_message(body.decode('utf-8', errors='replace')))
    if not isinstance(obj, dict):
        return dict(info, reason='invalid', hint=_message(obj))
    # Keep retry_after_seconds outside FIELDS: it must not loosen HTTP 400 FOK validation.
    extra = [dict(field=k, type=_shape(v)) for k,v in obj.items()
             if k not in FIELDS and not (status == 503 and k == 'retry_after_seconds')]
    info.update(reason=_classify(status, obj), body=obj, otherFields=len(extra), extra=extra, hint=_hint(obj),
                fokMessage=MESSAGE in (obj.get('error'),obj.get('errorMsg')))
    if capture_state is not None and info['reason'] == 'fok_with_id':
        capture_state.rejection_id = obj['orderID']
    return public(info)


def observe(response):
    seen = _capture.get()
    if seen is None or response.request.method != 'POST' or response.request.url.path != '/order':
        return
    seen.append(_inspect(response, seen))


def evidence(seen, *, fallback='missing', sdk_message=None, sdk_status=None):
    info = dict(seen[-1]) if seen else dict(version=VERSION, reason=fallback)
    if len(seen) > 1:
        info['reason'] = 'multiple'
    info['responses'] = len(seen)
    if sdk_message and not seen:
        info['sdkMessage'] = sdk_message
    if not seen and sdk_status:
        info['httpStatus'] = sdk_status
    return public(info)


def eligible(signed, order):
    return (getattr(signed, 'order_type', None) == 'FOK' and getattr(signed, 'side', None) == 'BUY'
            and not order.get('remoteId') and not order.get('tradeIds') and not order.get('integrityIssue')
            and not order.get('transactionsHashes') and not order.get('transactionHashes'))
