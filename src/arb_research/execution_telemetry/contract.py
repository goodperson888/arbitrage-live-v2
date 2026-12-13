"""Shared, versioned paper/live evidence; all price arithmetic is per share.

Local receipt/confirmation times are deliberately not exchange execution times.
This package contains no wallet, network, sizing or trading policy dependencies.
"""
from decimal import Decimal, InvalidOperation
import hashlib
import json

VERSION = 1
HORIZONS = (1, 3, 5, 10)
MAX_AGE_US = 2_000_000
SAMPLE_TOLERANCE_US = 750_000
MAX_LEVELS = 512


def decimal(value):
    try:
        if value is None or isinstance(value, bool):
            return None
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def identity(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False).encode()).hexdigest()


def opportunity_id(row):
    return identity(row['mode'], row['source'], row['accountId'], row.get('definitionHash'),
                    row['marketId'], row['side'])


def attempt_id(row):
    return identity(opportunity_id(row), row.get('orderId') or row['decisionUs'])


def compact_book(book, now):
    book = book or {}
    result = {key: book.get(key) for key in ('sourceUs', 'receivedUs', 'bidSourceUs', 'bidReceivedUs')}
    flags = []
    for kind, reverse in (('asks', False), ('bids', True)):
        levels = []
        for price, size in book.get(kind, ()):
            p, q = decimal(price), decimal(size)
            if p is None or q is None or not 0 < p < 1 or q <= 0:
                flags.append('invalid_levels')
                continue
            levels.append((p, q))
        levels.sort(reverse=reverse)
        result[kind] = [(str(p), str(q)) for p, q in levels[:MAX_LEVELS]]
        result[kind + 'Complete'] = len(levels) <= MAX_LEVELS
    source, received = book.get('sourceUs') or 0, book.get('receivedUs') or 0
    if not source or not received:
        flags.append('timestamps_missing')
    elif not (0 <= now - source <= MAX_AGE_US and 0 <= now - received <= MAX_AGE_US):
        flags.append('stale_or_future')
    if 'bidSourceUs' in book or 'bidReceivedUs' in book:
        bid_source, bid_received = book.get('bidSourceUs') or 0, book.get('bidReceivedUs') or 0
        if not bid_source or not bid_received or not (0 <= now-bid_source <= MAX_AGE_US and 0 <= now-bid_received <= MAX_AGE_US):
            flags.append('bid_stale_or_missing')
    if not result['asks'] or not result['bids']:
        flags.append('two_sided_book_missing')
    elif Decimal(result['bids'][0][0]) > Decimal(result['asks'][0][0]):
        flags.append('crossed_book')
    result['flags'] = sorted(set(flags))
    return result


def midpoint(book):
    if not book or book.get('flags') or not book.get('asks') or not book.get('bids'):
        return None
    return (Decimal(book['asks'][0][0]) + Decimal(book['bids'][0][0])) / 2


def markout(attempt, book, now, horizon):
    target = attempt['anchorUs'] + horizon * 1_000_000
    flags = list((book or {}).get('flags', ['book_missing']))
    if not 0 <= now - target <= SAMPLE_TOLERANCE_US:
        flags.append('sampling_gap')
    if now >= attempt['endUs']:
        flags.append('market_ended')
    if not attempt.get('clockSynced', False):
        flags.append('clock_unsynced_at_entry')
    result = dict(horizonSeconds=horizon, targetUs=target, sampledUs=now,
                  timeBasis=attempt['timeBasis'], sourceUs=(book or {}).get('sourceUs'),
                  receivedUs=(book or {}).get('receivedUs'), status='missing' if flags else 'observed',
                  flags=sorted(set(flags)), mid=None, midChange=None, midMinusVwap=None,
                  exitVwap=None, grossExitPnl=None, exitDepthStatus='unavailable',
                  exitFeeIncluded=False, sampledQuantity=attempt.get('quantity'))
    mid = midpoint(book) if not flags else None
    if mid is None:
        return result
    result['mid'] = str(mid)
    before, price = decimal(attempt.get('referenceMid')), decimal(attempt.get('vwap'))
    result['midChange'] = str(mid - before) if before is not None else None
    result['midMinusVwap'] = str(mid - price) if price is not None else None
    quantity = decimal(attempt.get('quantity'))
    cost = decimal(attempt.get('cost'))
    if quantity is None or quantity <= 0:
        return result
    remaining, proceeds = quantity, Decimal(0)
    for price, size in book['bids']:
        take = min(remaining, Decimal(size))
        proceeds += take * Decimal(price)
        remaining -= take
        if not remaining:
            break
    result['exitDepthStatus'] = 'complete' if not remaining else 'insufficient_recorded_depth'
    if not remaining:
        result['exitVwap'] = str(proceeds / quantity)
        result['grossExitPnl'] = str(proceeds - cost) if cost is not None else None
    return result


def bins(price, remaining):
    p = decimal(price)
    return (f'{int(p * 20) * 5:02d}-{int(p * 20) * 5 + 5:02d}' if p is not None else 'unknown',
            f'{max(0, int(remaining)) // 30 * 30:03d}-{max(0, int(remaining)) // 30 * 30 + 30:03d}')
