"""Bounded network evidence at the decision boundary. Never exports IDs or arbitrary strings."""
import json
import zlib

from . import book_freshness, feed_health, feed_recovery, time_sync
from .entry_audit import mapping
from .pricing import fresh

SIDES = ('UP', 'DOWN')
CLOCKS = ('synced', 'unsynced', 'expired', 'unreliable', 'skewed')
CLOCK_CAUSES = dict(time_sync.REASONS, ok='本次校时测量通过', uncertain='校时不确定度超限',
                    expired='校时证据超过有效期', correction='应用时间基准小幅调整',
                    future='校时记录晚于当前时间', unsynced='尚无可靠校时', rebuilding='公共连接重建中，等待新校时')
RESULTS = {'rebuilding': '开始重建', 'verifying': '等待验证', 'recovered': '恢复通过', 'failed': '恢复失败',
           'interrupted': '恢复中断', 'stopped': '恢复终止'}
BLOCKS = {'settlement_wait': '结算后复核余额，保留机会', 'wallet_wait': '等待核对余额，保留机会',
          'book_UP': 'UP 盘口缺失或过期', 'book_DOWN': 'DOWN 盘口缺失或过期',
          'clock': '校时不可用', 'clock_hold': '校时挂起或恢复复核中', 'fee': '费率不可用',
          'public': '公共行情恢复中'}


def eligible(data):
    checks = mapping(data.get('strategyChecks'))
    return (data.get('mode') == 'live' and data.get('side') in SIDES
            and all(checks.get(k) == 'passed' for k in ('signal', 'time', 'idle', 'cooldown', 'dedupe'))
            and checks.get('first_expired') != 'unmet' and checks.get('ema') != 'unmet')


def blockers(data, checks, suspended):
    if eligible(data) and data.get('code') in ('settlement_wait', 'wallet_wait'):
        return [data['code']]
    if not eligible(data) or not suspended and data.get('code') not in ('probe', 'book', 'clock', 'fee'):
        return []
    failed = {c['id'] for c in checks if not c['passed']}
    if suspended:
        failed.add('clock_hold')
    return [k for k in BLOCKS if k in failed]


def public_blocks(data):
    if not eligible(data):
        return []
    if 'dataBlocks' in data:
        codes = data['dataBlocks']
        return [BLOCKS[k] for k in BLOCKS if isinstance(codes, list) and k in codes]
    # Legacy probe waits have no direct feed evidence. Require both the actual wait
    # and failed book preflight. Never infer an order from a candidate warning.
    candidates = data.get('preflight')
    if data.get('code') == 'probe' and isinstance(candidates, list):
        return [side + ' 盘口预检不可用（旧版线索）' for side in SIDES
                if any(mapping(c).get('side') == side and c.get('allowed') is False
                       and c.get('code') == 'book' for c in candidates[:2])]
    return []


def _take(value, keys, **enums):
    value = mapping(value)
    result = {k: value[k] for k in keys.split() if type(value.get(k)) is int and abs(value[k]) < 2**63}
    for key, values in enums.items():
        if isinstance(value.get(key), str) and value[key] in values:
            result[key] = value[key]
    return result


def _samples(raw):
    samples = raw.get('samples')
    if not isinstance(samples, list):
        return []
    return [_take(v, 'rttUs offsetUs httpStatus', source=('binance', 'clob'),
                  status=time_sync.REASONS, failureCode=feed_health.FAILURES)
            for v in samples[:2] if mapping(v).get('source') in ('binance', 'clob')]


def clock(sync, now, correction=False, limit=500_000):
    sync = mapping(sync)
    result = _take(sync, 'atUs estimatedOffsetUs compensationUs uncertaintyUs measurementUncertaintyUs',
                   status=CLOCKS, reason=CLOCK_CAUSES)
    age = now-result['atUs'] if result.get('atUs') else None
    result['limitUs'] = min(500_000, limit)
    if sync.get('resetPending'):
        return dict(status='unsynced', reason='rebuilding')
    if correction:
        result.update(reason='correction', **_take(sync, 'anchorDeltaUs'))
    elif sync.get('status') == 'expired' or (age is not None and age > 45_000_000):
        result['reason'] = 'expired'
    elif age is not None and age < 0:
        result['reason'] = 'future'
    elif sync.get('status') == 'unsynced':
        result['reason'] = 'unsynced'
    elif sync.get('status') == 'synced' and result.get('uncertaintyUs', 1_000_001) > result['limitUs']:
        result['reason'] = 'uncertain'
    if age is not None:
        result['ageUs'] = age
    result['samples'] = _samples(sync)
    return result


def capture(snap, now, config):
    feed = mapping(snap.get('feed'))
    sync = feed.get('timeSync')
    stream = mapping(mapping(snap.get('health')).get('polymarket_book'))
    record = dict(clock=clock(sync, now, limit=config['maxClockUs']), books={},
                  ws=_take(stream, 'lastMessageUs lastPongUs', status=feed_health.STATUSES,
                           phase=feed_health.PHASES, failureCode=feed_health.FAILURES))
    for side in SIDES:
        book = mapping(mapping(snap.get('books')).get(side))
        item = _take(book, 'sourceUs receivedUs rawSourceUs rawReceivedUs',
                     freshnessSource=('market_stream', 'clob_rest_snapshot'))
        item['thresholdUs'] = config['maxBookAgeUs']
        item['fresh'] = fresh(book, now, config['maxBookAgeUs'])
        ws = mapping(feed.get('askReceipts')).get(side)
        item['stream'] = _take(ws, 'receivedUs sourceUs')
        check = mapping(feed.get('bookVerification')).get(side)
        item['rest'] = _take(check, 'atUs rttUs lastConfirmedUs httpStatus',
                             status=('confirmed', 'blocked', 'superseded'),
                             reasonCode=book_freshness.REASONS, failureCode=feed_health.FAILURES)
        record['books'][side] = item
    return record


def public_clock(raw):
    raw = mapping(raw)
    c = _take(raw, 'ageUs limitUs estimatedOffsetUs compensationUs uncertaintyUs measurementUncertaintyUs anchorDeltaUs',
              status=CLOCKS, reason=CLOCK_CAUSES)
    if c.get('reason') in CLOCK_CAUSES:
        c['message'] = CLOCK_CAUSES[c['reason']]
    if samples := _samples(raw):
        c['samples'] = samples
    return c


def _ages(fields, now):
    return {key[:-2]+'AgeUs': now-value for key, value in fields.items() if value}


def public(raw, now):
    raw = mapping(raw)
    ws = raw.get('ws')
    status = _take(ws, '', status=feed_health.STATUSES, phase=feed_health.PHASES, failureCode=feed_health.FAILURES)
    status.update(_ages(_take(ws, 'lastMessageUs lastPongUs'), now))
    result = dict(ws=status, clock=public_clock(raw.get('clock')), books={})
    for side in SIDES:
        item = mapping(mapping(raw.get('books')).get(side))
        book = _take(item, 'thresholdUs', freshnessSource=('market_stream', 'clob_rest_snapshot'))
        if type(item.get('fresh')) is bool:
            book['fresh'] = item['fresh']
        book.update(_ages(_take(item, 'sourceUs receivedUs rawSourceUs rawReceivedUs'), now))
        stream = _take(item.get('stream'), 'receivedUs sourceUs')
        if stream:
            book['stream'] = _ages(stream, now)
        rest = item.get('rest')
        check = _take(rest, 'rttUs httpStatus', status=('confirmed', 'blocked', 'superseded'),
                      reasonCode=book_freshness.REASONS, failureCode=feed_health.FAILURES)
        if check:
            check.update(_ages(_take(rest, 'atUs lastConfirmedUs'), now))
            if 'reasonCode' in check:
                check['message'] = book_freshness.REASONS[check['reasonCode']]
            book['rest'] = check
        result['books'][side] = book
    return result


def recovery(raw):
    event = _take(raw, 'durationMs', source=('automatic', 'manual'), reasonCode=feed_recovery.REASONS,
                  result=RESULTS, scope=('public', 'book'))
    if 'reasonCode' in event:
        event['reason'] = feed_recovery.REASONS[event['reasonCode']]
    return event


def cached(db, at, data):
    # Old observations are short-lived and only exist for some paths. Never join nearest timestamps.
    if not data.get('instanceId') or not data.get('configHash'):
        return None
    row = db.execute('SELECT body FROM observations WHERE at_us=?', (at,)).fetchone()
    if row:
        try:
            inflater = zlib.decompressobj()
            body = inflater.decompress(row[0], 4*1024*1024)
            if not inflater.eof:
                return None
            snap = mapping(json.loads(body))
            if all(snap.get(k) == data[k] for k in ('instanceId', 'configHash')):
                result = public(capture(snap, at, dict(maxClockUs=500000, maxBookAgeUs=2000000)), at)
                for book in result['books'].values():
                    book.pop('thresholdUs', None)
                    book.pop('fresh', None)
                result['clock'].pop('limitUs', None)
                result['fromCache'] = True
                return result
        except (ValueError, KeyError, TypeError, RecursionError, zlib.error, OverflowError):
            return None
    return None
