"""Observation only. Sample the decision grid, never request a quote or wait for a tick."""
from collections import deque
from contextlib import closing
from decimal import Decimal
import json
from math import isfinite
import sqlite3

from .order_rules import execution_cap
from .pricing import fresh

WINDOWS = (1, 3, 5, 10)
GROUPS = ('强顺势', '弱顺势', '横盘', '弱逆势', '强逆势', '短期反转', '缺测')
SECOND = 1_000_000
STAGES = {
    'RISK_REJECTED': '风控拦截', 'EXECUTION_RULE_REJECTED': '订单规则拦截',
    'SIGN_GATE_REJECTED': '签名前拦截', 'PREPARE_REJECTED': '签名准备失败',
    'SEND_GATE_REJECTED': '发送前拦截', 'ORDER_UNKNOWN': '结果未知待核对',
    'ORDER_SUBMITTING': '进入发送阶段', 'FOK_RETRY_INTENT': '重试准备中',
}


def _number(value):
    if type(value) in (float, int) and abs(value) < 1e15 and isfinite(value):
        return value


def public(raw):
    """Strict whitelist for history downloads, including old and incomplete records."""
    if not isinstance(raw, dict) or type(raw.get('version')) is not int or raw['version'] != 1 or raw.get('side') not in ('UP', 'DOWN'):
        return None
    if raw.get('group') not in GROUPS or type(raw.get('atUs')) is not int or not 0 < raw['atUs'] < 2**53:
        return None
    windows = raw.get('windows')
    if not isinstance(windows, dict):
        return None
    out = dict(version=1, side=raw['side'], atUs=raw['atUs'], group=raw['group'], windows={})
    for key in ('spot', 'bestAsk', 'depth', 'cap'):
        out[key] = _number(raw.get(key))
    for s in map(str, WINDOWS):
        row = windows.get(s)
        if isinstance(row, dict):
            out['windows'][s] = {k: _number(row.get(k)) for k in
                                 ('btcDelta', 'signedBps', 'askDelta', 'depthDelta', 'elapsedMs')}
    return out


def _change(current, old):
    if current is not None and old is not None:
        return round(current - old, 8)


def _book(book, now, fee, cap):
    if not fresh(book, now) or 'crossed_book' in book.get('flags', ()):
        return None, None, None
    levels = book.get('asks') or ()
    tick = book.get('tickSize') or fee.get('tickSize')
    limit = float(execution_cap(cap, dict(tickSize=tick))) if tick else None
    best = None
    depth = 0.0 if limit is not None else None
    for p, q in levels:
        price, size = float(p), float(q)
        if not (0 < price < 1 and 0 < size < 1e15):
            continue
        if best is None or price < best:
            best = price
        if limit is not None and price <= limit:
            depth += size
    return best, round(depth, 8) if depth is not None else None, limit


def _group(windows, spot, side):
    # Fixed descriptive bins, never strategy parameters. A reversal means a
    # material last-second move against the preceding two seconds.
    one, three = (windows[k]['signedBps'] for k in ('1', '3'))
    if three is None:
        return '缺测'
    if one is not None and abs(one) >= .5:
        # Compare t-3 to t-1 without subtracting returns with different bases.
        before, middle = spot-windows['3']['btcDelta'], spot-windows['1']['btcDelta']
        prior = round((middle-before)/before * (10000 if side == 'UP' else -10000), 6)
        if abs(prior) >= .5 and one*prior < 0:
            return '短期反转'
    if abs(three) < .5:
        return '横盘'
    return ('强' if abs(three) >= 3 else '弱') + ('顺势' if three > 0 else '逆势')


class Trail:
    def __init__(self):
        self.key = None
        self.frames = deque(maxlen=11)
        self.current = None

    def sample(self, snap, now, instance, cap):
        self.current = None
        feed, market = snap['feed'], snap.get('market') or {}
        sync, health = feed.get('timeSync') or {}, snap.get('health') or {}
        if not market.get('marketId') or sync.get('status') != 'synced':
            self.frames.clear()
            return
        key = (instance, market['marketId'], sync.get('generation'), feed.get('bookGeneration'),
               (feed.get('publicRecovery') or {}).get('generation'),
               tuple((health.get(name) or {}).get('lastFailureUs') for name in ('binance', 'polymarket_book')))
        if key != self.key or (self.frames and now // SECOND != self.frames[-1][0] // SECOND + 1):
            self.frames.clear()
        self.key = key
        spot = feed.get('spot') or {}
        price = float(spot['price']) if fresh(spot, now) else None
        if price is not None and not 0 < price < 1e15:
            price = None
        books = {side: _book(snap['books'].get(side), now, snap.get('fee') or {}, cap)
                 for side in ('UP', 'DOWN')}
        self.frames.append((now, price, books))

    def describe(self, side, now):
        if side not in ('UP', 'DOWN') or not self.frames or self.frames[-1][0] != now:
            return None
        _, spot, books = self.frames[-1]
        ask, depth, limit = books[side]
        windows = {}
        for seconds in WINDOWS:
            row = dict(btcDelta=None, signedBps=None, askDelta=None, depthDelta=None, elapsedMs=None)
            windows[str(seconds)] = row
            if len(self.frames) <= seconds:
                continue
            ts, old, previous = self.frames[-1-seconds]
            if abs(now-ts-seconds*SECOND) > 350_000:
                continue
            row['elapsedMs'] = round((now-ts)/1000, 3)
            old_ask, old_depth, old_limit = previous[side]
            row['askDelta'] = _change(ask, old_ask)
            if old_limit == limit:
                row['depthDelta'] = _change(depth, old_depth)
            row['btcDelta'] = _change(spot, old)
            if row['btcDelta'] is not None:
                row['signedBps'] = round(row['btcDelta']/old * (10000 if side == 'UP' else -10000), 6)
        result = dict(version=1, atUs=now, side=side, group=_group(windows, spot, side), windows=windows,
                      spot=spot, bestAsk=ask, depth=depth, cap=limit)
        return public(result)


def _status(kind, data):
    if kind in STAGES:
        return STAGES[kind]
    if kind in ('ORDER_ACK', 'ORDER_RECONCILED'):
        if data.get('status') == 'REJECTED' and data.get('rejectionCode') == 'fok_not_filled':
            return 'FOK 未整单成交'
        return {'REJECTED': '收到拒绝回执', 'UNKNOWN': '结果未知待核对', 'ACKNOWLEDGED': '待确认成交',
                'CANCELED': '零成交已结束'}.get(data.get('status'))


def summarize(events, instance):
    """One observation per first opportunity. Retries reuse decisionId; fills can be split."""
    rows, seen = [], set()
    rechecks = {}
    filled, settlements, stages = set(), {}, {}
    for kind, data in events:
        did = data.get('decisionId')
        if data.get('manualTest'):
            continue
        # Preserve the first motion sample but attribute the outcome of the
        # one optional local re-evaluation to that same opportunity.
        if kind == 'ATTEMPT' and did and data.get('recheckOfDecisionId'):
            rechecks[did] = data['recheckOfDecisionId']
        did = rechecks.get(did, did)
        if kind == 'FILL_CONFIRMED' and did:
            filled.add(did)
        elif kind == 'OFFICIAL_SETTLEMENT' and did and data.get('winner') in ('UP', 'DOWN'):
            settlements[did] = (data['winner'], Decimal(data['pnl']))
        elif did and (stage := _status(kind, data)):
            stages[did] = stage
        elif kind in ('ATTEMPT', 'RESIZE_REJECTED') and data.get('instanceId') == instance:
            mode = data.get('mode')
            motion = public(data.get('entryMotion') or (data.get('comparisonEvidence') or {}).get('entryMotion'))
            if not motion or mode not in ('observe', 'live'):
                continue
            key = (mode, data.get('marketId') or did, motion['side'])
            if key not in seen:
                rows.append((mode, did, motion, kind))
                seen.add(key)
    groups = {name: dict(group=name, live=0, observe=0, fills=0, settled=0, wins=0,
                         pnl=Decimal(0), maxLossStreak=0) for name in GROUPS}
    streaks = dict.fromkeys(GROUPS, 0)
    recent = deque(maxlen=20)
    for mode, did, motion, kind in sorted(rows, key=lambda row: row[2]['atUs']):
        name = motion['group']
        stats = groups[name]
        stats[mode] += 1
        status = '扩额不足' if kind == 'RESIZE_REJECTED' else '仅观察' if mode == 'observe' else '无确认成交'
        pnl = None
        if mode == 'live' and did:
            status = stages.get(did, status)
            if did in filled or did in settlements:
                stats['fills'] += 1
                status = '已成交待结算'
            if did in settlements:
                winner, net = settlements[did]
                won = winner == motion['side']
                stats['settled'] += 1
                stats['wins'] += int(won)
                stats['pnl'] += net
                streaks[name] = 0 if won else streaks[name]+1
                stats['maxLossStreak'] = max(stats['maxLossStreak'], streaks[name])
                status, pnl = ('方向胜' if won else '方向负'), str(net)
        recent.appendleft(dict(motion, mode=mode, status=status, pnl=pnl))
    return dict(version=1, instance=instance, count=len(rows), recent=list(recent),
                groups=[dict(g, pnl=str(g['pnl']) if g['settled'] else None) for g in groups.values()])


def report(path, instance):
    """On-demand indexed WAL reader, outside the engine lock and order thread."""
    kinds = (*STAGES, 'ORDER_ACK', 'ORDER_RECONCILED', 'ATTEMPT', 'RESIZE_REJECTED',
             'FILL_CONFIRMED', 'OFFICIAL_SETTLEMENT')
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        # Read in event order (not event timestamp): a later retry can supersede an earlier refusal.
        stream = db.execute(f"""SELECT kind, body FROM events WHERE seq IN (
            SELECT seq FROM events INDEXED BY event_kind_seq WHERE kind IN ({','.join('?' for _ in kinds)})
            ) ORDER BY seq""", kinds)
        return summarize(((kind, json.loads(body)) for kind, body in stream), instance)
