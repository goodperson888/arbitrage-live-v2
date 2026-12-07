"""Causal closed-candle patterns and exact streak triggers used by inventory."""
from .liquidity import SECOND

ROUND = 300 * SECOND
PATTERN_RULES = ('EG', 'D10', 'D20', 'DS10', 'DS20')


def candle_direction(bar):
    if bar is None or bar['close'] == bar['open']:
        return None
    return 'UP' if bar['close'] > bar['open'] else 'DOWN'


def body_fraction(bar):
    width = bar['high'] - bar['low']
    return abs(bar['close'] - bar['open']) / width if width > 0 else None


def pattern_trigger(case, rule, bars, lag_seconds=1):
    if rule not in PATTERN_RULES or lag_seconds < 0:
        raise ValueError('unsupported pattern or negative publication lag')
    start = case['startUs']
    current = bars.get(start - ROUND)
    if current is None or current['end_us'] != start:
        return None
    side = candle_direction(current)
    if side is None:
        return None
    previous = bars.get(start - 2 * ROUND)
    previous_valid = previous is not None and previous['end_us'] == current['open_us']
    if rule == 'EG':
        if not previous_valid or candle_direction(previous) not in ('UP', 'DOWN') or candle_direction(previous) == side:
            return None
        lo, hi = sorted((current['open'], current['close']))
        old_lo, old_hi = sorted((previous['open'], previous['close']))
        if not (lo <= old_lo and hi >= old_hi):
            return None
        entry_side = side
    else:
        fraction = body_fraction(current)
        threshold = .1 if rule.endswith('10') else .2
        if fraction is None or fraction > threshold + 1e-12:
            return None
        if rule.startswith('DS') and (not previous_valid or candle_direction(previous) != side):
            return None
        entry_side = 'DOWN' if side == 'UP' else 'UP'
    return dict(side=entry_side, readyUs=start + lag_seconds * SECOND,
                referenceSide=side, marketId=case['marketId'], source='binance_closed',
                rule=rule, signalOpenUs=current['open_us'], signalEndUs=current['end_us'],
                bodyFraction=body_fraction(current), candle=dict(current),
                precedingCandle=dict(previous) if previous_valid else None)


def extended_trigger(case, rule, source, bars, official, lag_seconds=1):
    if rule == 'F1':
        k = 1
    elif rule in tuple(f'R{n}' for n in range(2, 8)):
        k = int(rule[1:])
    else:
        raise ValueError('unsupported exact streak')
    start = case['startUs']
    times = [start - i * ROUND for i in range(1, k + 2)]
    if source == 'binance_closed':
        history = [bars.get(t) for t in times]
        sides = [candle_direction(b) for b in history]
        ready = start + lag_seconds * SECOND
    elif source == 'official':
        history = [official.get(t) for t in times]
        if any(m is None or m['availableUs'] is None for m in history):
            return None
        sides = [m['winner'] for m in history]
        ready = max(start, *(m['availableUs'] for m in history))
    else:
        raise ValueError('unknown direction source')
    reference = sides[0]
    if (reference not in ('UP', 'DOWN') or any(s != reference for s in sides[:k])
            or sides[k] not in ('UP', 'DOWN') or sides[k] == reference):
        return None
    side = reference if rule == 'F1' else ('DOWN' if reference == 'UP' else 'UP')
    return {'side': side, 'readyUs': ready, 'referenceSide': reference,
            'marketId': case['marketId'], 'source': source}
