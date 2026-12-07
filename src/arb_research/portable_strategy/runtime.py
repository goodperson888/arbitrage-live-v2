"""Deterministic entry-opportunity state machine shared by paper and live.

State is mutated explicitly. Hosts persist events, reconcile executions and
settlements, and reset windows/steps after those outcomes. No orders are sent.
"""
from decimal import Decimal as D

from .liquidity import SECOND, book_allowed, buy_budget, price_cap
from .signals import ROUND, direction, ema_allows, trigger


def probe(spec, market, books, feed, data, now, trail, probes, *, quote_budget=buy_budget):
    """Record the first complete base-1U opportunity, including EMA rejections.

    Returns the newly recorded probe for the host to journal, or None. Probe
    timestamps must be retained across restarts and cleared at market change.
    """
    if spec['mode'] in ('window', 'engulfing'):
        return None
    side, _, features = direction(spec, market, feed, data, now, trail)
    key = f'{spec["id"]}|{side}'
    if not side or key in probes:
        return None
    book = books.get(side)
    if not book_allowed(spec, book, now):
        return None
    fill = quote_budget(book['asks'], D(1), price_cap(spec))
    if fill:
        probes[key] = dict(side=side, atUs=now, allowed=ema_allows(spec, side, data, now), features=features)
        return dict(key=key, probe=probes[key])
    return None


def decide(account, spec, market, books, feed, data, now, trail, probes, *,
           emit, finish_chain, quote_budget=buy_budget, base_amount='1', order_delay_us=300_000):
    """Mutate one account's opportunity state and return its current reason.

    emit(kind, **details) is called after the corresponding state transition.
    finish_chain(reason) belongs to the host's cash/settlement accounting.
    A pending record is an order intent, never evidence of exchange acceptance.
    """
    a = account
    if a['stopped']:
        return '11档失败，账户已归档' if a.get('failureStopped') else '余额不足，账户已停止'
    if not market:
        return '等待市场'
    remaining = (market['endUs'] - now) / SECOND
    if not spec['minRemaining'] <= remaining <= spec['maxRemaining'] or now >= market['endUs']:
        return f'等待剩余{spec["maxRemaining"]}–{spec["minRemaining"]}秒'
    if feed.get('timeSync', {}).get('status') != 'synced':
        return '校时未就绪或已过期'
    if a['window'] and not a['position'] and now >= a['window']['expiresUs']:
        a['window'] = None
        emit('WINDOW_ENDED')
    if spec['mode'] in ('window', 'engulfing'):
        signal = trigger(spec, market, data, now)
        key = market['marketId']
        if signal and a['seenTrigger'] != key:
            a['seenTrigger'] = key
            if not a['window'] and not a['position'] and not a['pending']:
                horizon = spec.get('horizon', 1)
                a['window'] = dict(side=signal['side'], targetStartUs=market['startUs'],
                                   expiresUs=market['startUs'] + horizon * ROUND if horizon else 2 ** 63 - 1)
            emit('TRIGGER_SEEN')
        if not a['window']:
            return '等待新的同向阈值或吞没信号'
        side, features = a['window']['side'], dict(window=a['window'])
    else:
        side, reason, features = direction(spec, market, feed, data, now, trail)
        if not side:
            return reason
    if a['position'] or a['pending']:
        return '已有持仓或待执行订单'
    if now < a['availableUs']:
        return '等待官方结果和结束后60秒资金释放'
    flag = f'{market["marketId"]}|{side}'
    if flag in a['attempted']:
        return '本场该方向已提交，不补单'
    first = None if spec['mode'] in ('window', 'engulfing') else probes.get(f'{spec["id"]}|{side}')
    if spec['mode'] not in ('window', 'engulfing') and not first:
        return '等待首个1U可成交机会'
    if first and not first['allowed']:
        return '首个机会被EMA拒绝，本场该方向不补找'
    if first and first['atUs'] != now:
        return '首个可成交机会已过去，不在本场补找'
    base = D(base_amount)
    if not base.is_finite() or base <= 0 or order_delay_us < 0:
        raise ValueError('base amount must be positive and order delay nonnegative')
    budget = base * D(2) ** a['step'] if a['sizing'] == 'martin11' else base
    if D(a['cash']) < budget:
        a['stopped'] = True
        a['stopReason'] = '余额不足'
        finish_chain('stop')
        emit('BANKROLL_STOP', budget=str(budget))
        return '余额不足下一档，账户停止'
    book = books.get(side)
    if not book_allowed(spec, book, now):
        return '盘口陈旧或卖一不在入场范围'
    if not quote_budget(book['asks'], D(1), price_cap(spec)):
        return '等待首个1U完整深度机会'
    # Resize the first complete 1U opportunity once; never search for later depth.
    a['attempted'].append(flag)
    fill = quote_budget(book['asks'], budget, price_cap(spec))
    if not fill:
        a['noFills'] += 1
        emit('RESIZE_REJECTED', marketId=market['marketId'], side=side, budget=str(budget))
        return '当前倍投金额深度不足，本场该方向不补单'
    a['pending'] = dict(market=market, side=side, budget=str(budget), cap=str(price_cap(spec)),
                        decisionUs=now, dueUs=now + order_delay_us, decisionVwap=fill['vwap'], features=features)
    emit('ATTEMPT', marketId=market['marketId'], side=side, budget=str(budget))
    if order_delay_us == 300_000:
        return '已提交模拟订单，等待300毫秒执行'
    return '已生成订单意图，等待执行器确认'
