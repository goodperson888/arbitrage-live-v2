"""Causal T121 closed-volume signals, window and round transitions. No I/O."""
from decimal import Decimal as D
import math
from statistics import median
from threading import Lock

from .liquidity import SECOND, book_allowed, buy_budget, fresh, price_cap

MINUTE = 60 * SECOND
ROUND = 5 * MINUTE
CAP = price_cap({'strictCap': True})


def match(history, groups):
    """Newest closed bar first. Volume is in BTC, not quote notional."""
    b, prior = history[:2]
    o, h, low, c = [round(b[k]*100) for k in ('open','high','low','close')]
    color = (c>o)-(c<o)
    if not color:
        return {}
    body, span = abs(c-o), h-low
    size = '大' if body*10 >= span*7 else '小' if body*10 < span*3 else '中'
    cone = int(min(o,c)*2 > h+low) - int(max(o,c)*2 < h+low)
    volumes = {'无'}
    prev = [round(x['volume']*1e8) for x in history[1:21]]
    current = round(b['volume']*1e8)
    if min(prev)>0:
        for label, base in [('均量',sum(prev)),('中位量',20*median(prev))]:
            for mult in (1.5,2,3,4,5):
                if 20*current >= mult*base:
                    volumes.add(f'{label}{mult}倍')
    col = '阳' if color==1 else '阴'
    if cone:
        wick = min(o,c)-low if cone==1 else h-max(o,c)
        shapes = {p for p, d, n in [('P1',span,3),('P2',span,4),('P3',wick,3),('P4',wick,4)] if body*n<d}
        colors = {'不限',col,'同色' if cone==color else '异色'}
        zones = {'全部'}
        edge = low if cone==1 else -h
        old = round(prior['low' if cone==1 else 'high']*100)*cone
        if edge < old:
            zones.add('破位')
            if c*cone > old:
                zones.update(('收回','全收回' if o*cone>old else '仅收盘收回'))
            else:
                zones.add('未收回')
        else:
            zones.add('未破' if edge>old else '相等')
        for n in (2,3,4):
            for sign, label in ((1,'同向'),(-1,'反向')):
                if all((a['close']-a['open'])*cone*sign>0 for a in history[1:n+1]):
                    zones.add(f'前{n}连{label}')
    hits = {}
    for group, row in groups.items():
        family, volume, shape, side, tint, zone = row['params']
        if volume not in volumes:
            continue
        if family in ('爆量','基准'):
            if shape in ('全部',size) and side in ('双向',col+'线'):
                hits[group] = color
        elif (cone and shape in shapes and tint in colors and zone in zones and
              side in ('双向','涨锥' if cone==1 else '跌锥')):
            hits[group] = cone
    return hits


class CandleBuffer:
    def __init__(self):
        self.lock = Lock()
        self.minutes = {}
        self.revision = 0

    def accept(self, bar, received):
        if not isinstance(bar, dict) or type(received) is not int:
            return
        t = bar.get('openUs')
        if (type(t) is not int or t % MINUTE or type(bar.get('endUs')) is not int or
                bar['endUs'] != t + MINUTE or received < t + MINUTE):
            return
        fields = ('open', 'high', 'low', 'close', 'volume')
        try:
            prices = {k: float(bar[k]) for k in fields}
        except (KeyError, TypeError, ValueError, OverflowError):
            return
        if not all(not isinstance(bar[k], bool) and math.isfinite(x * 1e8) and x > 0
                   for k, x in prices.items()):
            return
        if not prices['low'] <= min(prices['open'],prices['close']) <= max(prices['open'],prices['close']) <= prices['high']:
            return
        with self.lock:
            if t not in self.minutes:
                self.minutes[t] = dict(prices, received=received)
                if len(self.minutes)>130:
                    del self.minutes[min(self.minutes)]
                self.revision += 1

    def accept_bar(self, bar, received_us):
        self.accept(bar, received_us)

    def history(self, start):
        with self.lock:
            bars = [self.minutes.get(start-i*MINUTE) for i in range(105,0,-1)]
        if not all(bars):
            return [], 0, sum(bool(x) for x in bars)
        candles = []
        for i in range(100,-1,-5):
            block = bars[i:i+5]
            candles.append(dict(open=block[0]['open'],close=block[-1]['close'],
                                low=min(x['low'] for x in block),high=max(x['high'] for x in block),
                                volume=sum(round(x['volume']*1e8) for x in block)/1e8))
        return candles, max(start+SECOND,max(r['received'] for r in bars)), 105


def is_gap(last_tick_us, now, changed, last_end_us, start_us):
    return ((last_tick_us is not None and now - last_tick_us > 10 * SECOND) or
            (changed and last_end_us is not None and start_us != last_end_us))


def reset_gap(account, *, cancel_pending, finish_chain):
    """Cancel only a host-confirmed unsubmitted intent. Never discard an open trade."""
    a = account
    if a['stopped'] or not (a['window'] or a.get('cycleTrades', a.get('step')) or a['pending'] or a['position']):
        return False
    a['window'] = None
    if a['pending']:
        cancel_pending()
    if a['position']:
        a.update(segmentResetPending=True, gapPending=True)
    else:
        a['segmentLossStreak'] = 0
        finish_chain('gap')
        a['step'] = 0
    return True


def _check_step(step):
    if type(step) is not int or not 0 <= step <= 10:
        raise ValueError('T121 仅支持第1至11档')


def round_result(step, won, gap_pending=False):
    """Apply once per *settled* position, after official confirmation, never on a miss."""
    _check_step(step)
    if type(won) is not bool or type(gap_pending) is not bool:
        raise ValueError('结算胜负及断档标识必须是布尔值')
    kind = 'win' if won else 'failure' if step == 10 else 'gap' if gap_pending else None
    return dict(kind=kind, step=0 if kind else step+1, clearWindow=kind is not None,
                stop=kind == 'failure')


def entry_time(market, now):
    return bool(market and market['endUs'] - market['startUs'] == ROUND and
                market['startUs'] <= now < market['endUs'] - MINUTE)


def expire_window(a, now):
    if not a['position'] and not a['pending'] and a['window'] and now >= a['window']['expiresUs']:
        a['window'] = None
        return True
    return False


def signal_side(sign, action):
    if sign not in (-1, 1) or action not in ('顺', '反'):
        raise ValueError('无效的信号方向')
    return 'UP' if (sign > 0) == (action == '顺') else 'DOWN'


def open_window(a, side, horizon, start):
    if a['stopped'] or a['position'] or a['pending'] or a['window'] or not side:
        return False
    a['window'] = dict(side=side, targetStartUs=start,
                       expiresUs=start + horizon * ROUND if horizon else 2**63 - 1)
    return True


def direction(spec, market, feed, data, now, trail=()):
    """Fresh trigger, not the side of a previously locked window. A miss can be final."""
    if not entry_time(market, now):
        return None, '等待本场开始或已到末60秒', {'ready': False}
    if feed.get('timeSync', {}).get('status') != 'synced':
        return None, '校时未就绪或已过期', {'ready': False}
    start = market['startUs']
    buf = data.get('t121')
    bars, ready, count = buf.history(start) if buf is not None else ([], 0, 0)
    features = dict(ready=False, count=count, readyUs=ready or None, barEndUs=start)
    if not bars or now < ready:
        return None, '等待连续105根已收盘分钟线及发布延迟', features
    group = spec['group']
    sign = match(bars, {group: spec}).get(group)
    features.update(ready=True, volume=bars[0]['volume'], sign=sign)
    if sign is None:
        return None, '本场K线未命中', features
    return signal_side(sign, spec['action']), '本场K线命中', features


def probe(spec, market, books, feed, data, now, trail, probes, *, quote_budget=buy_budget):
    """T121 does not use inventory's first-1U probe or EMA gate."""
    return None


def try_entry(a, market, books, now, *, quote_budget=buy_budget, base_amount='1',
              order_delay_us=300_000, cached_book_quote=None):
    """On a synced, eligible grid. Bulk paper and single-version hosts use this same path."""
    w = a['window']
    if a['stopped'] or not w or a['position'] or a['pending']:
        return None, '账户已停止、没有窗口或已有持仓/待执行单'
    if now < a['availableUs']:
        return None, '等待结算资金释放'
    if a.get('lastAttempt') == market['marketId']:
        return None, '本场已提交，不补单'
    _check_step(a['step'])
    if a['sizing'] != 'martin11' or type(order_delay_us) is not int or order_delay_us < 0:
        raise ValueError('T121 需使用11档倍投及非负整数延迟')
    base = D(base_amount)
    if not base.is_finite() or base <= 0:
        raise ValueError('基础预算必须为有限正数')
    budget = base * (1 << a['step'])
    if D(a['cash']) < budget:
        a.update(stopped=True, stopReason='余额不足', window=None)
        return 'BANKROLL_STOP', '余额不足下一档，账户停止'
    side = w['side']
    book = books.get(side)
    if not fresh(book, now):
        return None, '盘口缺失或超过2秒'
    # The quote callback must only consume positive asks <= CAP. In particular
    # the caller must never round the exclusive bound up to the next tick.
    if cached_book_quote is not None:
        fill = cached_book_quote(book, str(budget), CAP)
    else:
        if not book_allowed({'askMin': 0, 'strictCap': True}, book, now):
            return None, '卖盘为空或卖一不低于0.50'
        fill = quote_budget(book['asks'], budget, CAP)
    if not fill:
        return None, '等待低于0.50且足够当前档完整预算的盘口'
    a['lastAttempt'] = market['marketId']
    a['pending'] = dict(market=market, side=side, budget=str(budget), cap=str(CAP), decisionUs=now,
                        decisionVwap=fill['vwap'], dueUs=now + order_delay_us, features=dict(window=w))
    return 'ATTEMPT', '已生成订单意图，等待执行器确认'


def decide(account, spec, market, books, feed, data, now, trail, probes, *,
           emit, finish_chain, quote_budget=buy_budget, base_amount='1', order_delay_us=300_000):
    """One version, once on each new second. Persist even a consumed negative trigger."""
    a = account
    if not market:
        return '等待市场'
    if expire_window(a, now):
        emit('WINDOW_ENDED')
    if a['stopped']:
        return '账户已停止'
    if not entry_time(market, now):
        return '等待本场开始或已到末60秒'
    if feed.get('timeSync', {}).get('status') != 'synced':
        return '校时未就绪或已过期'
    reason = '本场信号已检查，等待新窗口'
    if a.get('seenTrigger') != market['marketId']:
        side, reason, features = direction(spec, market, feed, data, now, trail)
        if features['ready']:
            a['seenTrigger'] = market['marketId']
            open_window(a, side, spec['horizon'], market['startUs'])
            emit('TRIGGER_SEEN', marketId=market['marketId'], side=side, features=features)
    if not a['window']:
        return reason
    kind, reason = try_entry(a, market, books, now, quote_budget=quote_budget,
                             base_amount=base_amount, order_delay_us=order_delay_us)
    if kind == 'BANKROLL_STOP':
        finish_chain('stop')
        emit(kind)
    elif kind == 'ATTEMPT':
        p = a['pending']
        emit(kind, marketId=market['marketId'], side=p['side'], budget=p['budget'])
    return reason
