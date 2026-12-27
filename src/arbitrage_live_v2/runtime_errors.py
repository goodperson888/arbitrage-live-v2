"""Bounded, anonymous diagnostics, separate from the immutable trading events."""
import hashlib
import json
import re

from . import __version__, account_health, review_diagnostics
from .common import Rejected, canonical

MINUTE = 60_000_000
AREAS = {'state': '读取控制台', 'action': '控制台操作', 'decision': '策略运行', 'feed': '行情线程',
         'market': '行情接收', 'snapshot': '盘口快照', 'fee': '市场费率', 'account': '账户核对',
         'credentials': '账户连接', 'prepare': '订单准备', 'submit': '订单发送', 'reconcile': '订单核对',
         'review_fee': '手续费复核', 'review_rejection': '拒单复核', 'cancel': '撤单核对',
         'prewarm': '市场预热', 'diagnostics': '诊断采样', 'worker': '后台任务'}
MODULES = set('engine server account_health cli transport account_setup marketdata fee_review trade_reconciliation '
              'manual_test entry_status audit_history sdk_metadata credential_bootstrap store diagnostics '
              'pricing common recovery order_rules network sdk_clock execution_diagnostics'.split())
TYPES = set('KeyError TypeError AttributeError IndexError RuntimeError ValueError AssertionError ArithmeticError '
            'TimeoutError ConnectionError FileNotFoundError OSError OperationalError IntegrityError JSONDecodeError '
            'RequestRejectedError RateLimitError TransportError UnexpectedResponseError ReadTimeout '
            'ConnectTimeout ProxyError RemoteProtocolError InvalidOperation'.split())


def public(raw):
    result = {}
    for key, choices in [('area', AREAS), ('module', MODULES), ('errorType', TYPES),
                         ('stage', review_diagnostics.STEPS), ('failureCode', account_health.FAILURES)]:
        value = raw.get(key)
        if isinstance(value, str) and value in choices:
            result[key] = value
    for key, low, high in [('line', 1, 999999), ('httpStatus', 100, 599)]:
        value = raw.get(key)
        if type(value) is int and low <= value <= high:
            result[key] = value
    for key, pattern in [('fingerprint', '[a-f0-9]{12}'), ('version', r'[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}')]:
        if isinstance(raw.get(key), str) and re.fullmatch(pattern, raw[key]):
            result[key] = raw[key]
    parts = [AREAS.get(result.get('area'), '运行异常'), review_diagnostics.STEPS.get(result.get('stage')),
             account_health.FAILURES.get(result.get('failureCode')), result.get('errorType')]
    if 'httpStatus' in result:
        parts.append(f"状态码 {result['httpStatus']}")
    if 'module' in result and 'line' in result:
        parts.append(f"{result['module']}.py 第 {result['line']} 行")
    if 'fingerprint' in result:
        parts.append('#' + result['fingerprint'])
    return dict(result, message=' · '.join(filter(None, parts)))


def capture(store, area, exc, *, stage=None):
    # Never stringify an exception, request, response, filename or local variable.
    if isinstance(exc, Rejected):
        return
    try:
        name = type(exc).__name__
        raw = dict(area=area, version=__version__, stage=stage, errorType=name, **account_health.failure(exc))
        tb = exc.__traceback__
        while tb:
            module = tb.tb_frame.f_globals.get('__name__', '')
            if module.startswith('arbitrage_live_v2.') and module.split('.')[-1] in MODULES:
                raw.update(module=module.split('.')[-1], line=tb.tb_lineno)
            tb = tb.tb_next
        raw['fingerprint'] = hashlib.sha256(canonical(raw)).hexdigest()[:12]
        data = public(raw)
        with store.lock:
            now = store.clock()
            minute = now // MINUTE
            store.db.execute('''INSERT INTO runtime_errors VALUES (?,?,?,?,?,1)
                ON CONFLICT(minute, fingerprint) DO UPDATE SET first_us=min(first_us,excluded.first_us),
                last_us=max(last_us,excluded.last_us), n=n+1''',
                (minute, data['fingerprint'], canonical(data).decode(), now, now))
            if getattr(store, '_error_prune_minute', None) != minute:
                store.db.execute('DELETE FROM runtime_errors WHERE minute < ?', (minute - 14*1440,))
                store._error_prune_minute = minute
    except Exception:
        # A broken clock or unavailable database must not mask the original failure.
        return


def rows(db, start, end, *, recent=False):
    order = 'last_us DESC LIMIT 12' if recent else 'first_us'
    query = ('SELECT body,first_us,last_us,n FROM runtime_errors WHERE first_us>=? AND first_us<? '
             'ORDER BY ' + order)
    for body, first, last, count in db.execute(query, (start, end)):
        yield dict(public(json.loads(body)), firstUs=first, lastUs=last, records=count)


def latest(store):
    with store.lock:
        return list(rows(store.db, 0, 2**63-1, recent=True))
