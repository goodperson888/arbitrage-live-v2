"""Preserve only the shape of one /order reply before SDK 0.22 discards fields."""
from contextlib import contextmanager
from contextvars import ContextVar
import json

# Exact RejectedOrder message in polymarket.models.clob.order_response, SDK 0.22.0.
MESSAGE = "order couldn't be fully filled. FOK orders are fully filled or killed."
CONFIRMATION = '确认平台无此单成交或扣款，复核历史FOK拒单'
_capture = ContextVar('fok_receipt', default=None)


@contextmanager
def capture():
    seen = []
    token = _capture.set(seen)
    try:
        yield seen
    finally:
        _capture.reset(token)


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate response field')
    return result


def _classify(response):
    # Never retain headers, body, request, or user-supplied error text.
    if response.status_code not in (200, 400):
        return None
    media = response.headers.get('content-type', '').partition(';')[0].strip().lower()
    body = response.read()
    if len(body) > 4096:
        return None
    if media == 'text/plain' and response.status_code == 400:
        return 'http_400' if body.strip() == MESSAGE.encode('ascii') else None
    if media != 'application/json':
        return None
    obj = json.loads(body, object_pairs_hook=_unique)
    if not isinstance(obj, dict):
        return None
    if response.status_code == 400:
        return 'http_400' if obj == {'error': MESSAGE} else None
    if obj.get('success') is not False or obj.get('errorMsg') != MESSAGE:
        return None
    if set(obj) - {'errorMsg','success','orderID','status','tradeIDs','transactionsHashes','makingAmount','takingAmount'}:
        return None
    if (obj.get('orderID') != '' or obj.get('status') != '' or obj.get('tradeIDs', []) != []
            or obj.get('transactionsHashes', []) != []):
        return None
    if all(obj.get(k) in ('', '0', '0.0') for k in ('makingAmount','takingAmount')):
        return 'structured'
    return None


def observe(response):
    seen = _capture.get()
    if seen is None or response.request.method != 'POST' or response.request.url.path != '/order':
        return
    try:
        seen.append(_classify(response))
    except (ValueError, RecursionError):
        seen.append(None)


def eligible(signed, order):
    return (getattr(signed, 'order_type', None) == 'FOK' and getattr(signed, 'side', None) == 'BUY'
            and not order.get('remoteId') and not order.get('tradeIds') and not order.get('integrityIssue'))
