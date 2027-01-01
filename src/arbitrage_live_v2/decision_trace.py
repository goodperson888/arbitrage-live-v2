"""One-sided, bounded comparison evidence. No signal evaluation or order construction."""
from decimal import Decimal

from . import clock_recovery, entry_audit, order_rules
from .common import dec
from .entry_audit import mapping, number
from .pricing import fresh

STAGES = ('signal', 'probe', 'resize', 'intent', 'preflight', 'observe', 'risk', 'retry', 'hold')
STATES = ('missing', 'stale', 'empty', 'below_min', 'above_cap', 'in_range')


def _depth(book, ws, fee, now, cap, minimum):
    out = dict(state='missing', wsSourceUs=ws.get('sourceUs'), wsReceivedUs=ws.get('receivedUs'))
    if not book:
        return out
    out.update(freshnessSource=book.get('freshnessSource'), sourceUs=book.get('sourceUs'),
               receivedUs=book.get('receivedUs'), rawSourceUs=book.get('rawSourceUs', book.get('sourceUs')),
               rawReceivedUs=book.get('rawReceivedUs', book.get('receivedUs')),
               verifiedUs=mapping(book.get('verification')).get('receivedUs'))
    tick = book.get('tickSize') or fee.get('tickSize')
    limit = None
    if tick and dec(tick) in order_rules.SHARE_DECIMALS and dec(tick) <= cap:
        limit = order_rules.execution_cap(cap, dict(tickSize=tick))
        out.update(tickSize=str(tick), cap=str(limit))
    best, size, total, levels = None, None, Decimal(0), 0
    for p, q in book.get('asks', ()):
        price, qty = dec(p), dec(q)
        if price <= 0 or qty <= 0:
            continue
        if best is None or price < best:
            best, size = price, qty
        if limit is not None and price <= limit:
            total += qty
            levels += 1
    if best is not None:
        out.update(bestAsk=str(best), bestAskShares=str(size))
    if limit is not None:
        out.update(availableShares=str(total), levels=levels)
    out['state'] = ('stale' if not fresh(book, now) else 'empty' if best is None else
                    'below_min' if best < minimum else 'above_cap' if best > cap else 'in_range')
    return out


def _stage(code, events, suspended, retry):
    if suspended or code == 'post_only':
        return 'hold'
    if retry:
        return 'retry'
    if 'RESIZE_REJECTED' in events:
        return 'resize'
    if 'ATTEMPT' in events:
        return {'observed': 'observe', 'intent': 'intent', 'risk': 'risk'}.get(code, 'preflight')
    if code in ('probe', 'probe_expired', 'ema', 'book'):
        return 'probe'
    if code in ('risk', 'stopped'):
        return 'risk'
    return 'signal' if code in ('signal', 'time') else 'hold'


def capture(runtime, state, inst, bundle, snap, now, evidence, view, events, suspended, retry):
    spec = bundle['strategy']['definition']
    market, feed, fee = snap.get('market') or {}, snap['feed'], snap.get('fee') or {}
    side = evidence.get('side')
    first = state['probes'].get(f"{spec['id']}|{side}", {}) if side and market == state['market'] else {}
    spot = feed.get('spot') or {}
    opening = feed.get('opens', {}).get(str(market.get('startUs')), {})
    cap = runtime.price_cap(spec)
    metrics = evidence['metrics']
    trace = dict(schemaVersion=1, atUs=now, marketStartUs=market.get('startUs'), marketEndUs=market.get('endUs'),
                 mode=evidence['mode'], side=side, sizing=bundle['sizing']['mode'], level=evidence['level'],
                 budget=evidence['budget'], amountMode=evidence['amountMode'],
                 stage=_stage(evidence['code'], events, suspended, retry), probeAtUs=first.get('atUs'),
                 probeAllowed=first.get('allowed'), spot=spot.get('price'), spotSourceUs=spot.get('sourceUs'),
                 anchor=opening.get('price'), barEndUs=view.get('indicatorEndUs'), atr=metrics.get('ATR'),
                 score=metrics.get('共享核心距离分数'), askMin=spec.get('askMin'), strategyCap=str(cap),
                 feeRate=fee.get('rate'), feeExponent=fee.get('exponent'))
    trace.update(reasonCode=evidence.get('code'), recoveryStage=evidence.get('recoveryStage'))
    if spec['mode'] == 't121':
        if not suspended and 'ATTEMPT' not in events and evidence['code'] in ('book', 'depth'):
            trace['stage'] = 'preflight'
        trace.update(volumeBTC=metrics.get('上根五分钟成交量（BTC）'),
                     volumeMinutes=metrics.get('连续量价分钟线 / 所需 105 根'))
    if side:
        trace['book'] = _depth(snap['books'].get(side), feed.get('askReceipts', {}).get(side, {}),
                               fee, now, cap, dec(spec['askMin']))
    return dict(public(trace), strategyId=spec['id'], definitionHash=bundle.get('definitionHash'),
                sourceHash=bundle.get('runtime', {}).get('sourceHash'), configHash=inst.get('configHash'),
                instanceId=inst['id'])


def _fields(raw, enums, times, decimals):
    out = {k: raw[k] for k, choices in enums.items() if raw.get(k) in choices}
    for key in times:
        if type(raw.get(key)) is int and 0 <= raw[key] < 2**53:
            out[key] = raw[key]
    for key in decimals:
        value = raw.get(key)
        if type(value) in (str, int, float) and len(str(value)) <= 32 and (text := number(value)) is not None:
            if 'E' not in text:
                out[key] = text
    return out


def public(raw):
    raw = mapping(raw)
    if raw.get('schemaVersion') != 1 or type(raw.get('atUs')) is not int or not 0 <= raw['atUs'] < 2**53:
        return None
    out = _fields(raw, dict(mode=('live', 'observe'), side=('UP', 'DOWN'), sizing=('fixed', 'martin11'),
                            amountMode=('principal', 'total'), stage=STAGES,
                            reasonCode=tuple(entry_audit.LABELS), recoveryStage=tuple(clock_recovery.STAGES)),
                  ('atUs', 'marketStartUs', 'marketEndUs', 'probeAtUs', 'spotSourceUs', 'barEndUs'),
                  ('budget', 'spot', 'anchor', 'atr', 'score', 'askMin', 'strategyCap', 'feeRate', 'feeExponent'))
    out['schemaVersion'] = 1
    if type(raw.get('volumeMinutes')) is int and 0 <= raw['volumeMinutes'] <= 105:
        out['volumeMinutes'] = raw['volumeMinutes']
        out.update(_fields(raw, {}, (), ('volumeBTC',)))
    if type(raw.get('level')) is int and 1 <= raw['level'] <= 11:
        out['level'] = raw['level']
    for key in ('probeAllowed', 'probeQuotePassed'):
        if type(raw.get(key)) is bool:
            out[key] = raw[key]
    if book := mapping(raw.get('book')):
        out['book'] = _fields(book, dict(state=STATES, freshnessSource=('market_stream', 'clob_rest_snapshot')),
                              ('sourceUs', 'receivedUs', 'rawSourceUs', 'rawReceivedUs', 'verifiedUs',
                               'wsSourceUs', 'wsReceivedUs', 'levels'),
                              ('bestAsk', 'bestAskShares', 'tickSize', 'cap', 'availableShares'))
    return out
