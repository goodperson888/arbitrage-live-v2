"""One reviewed FOK, independent of automatic strategy authorization and sizing."""
from __future__ import annotations

from decimal import Decimal as D
import time
from uuid import uuid4

from . import readiness, entry_audit, manual_depth
from .manual_depth import NOMINAL
from .common import Rejected, canonical, dec, digest

TTL = 30
CONFIRM = '确认真实试单'


def checks(engine, state, inst, snap, now, order=None, *, cap=None):
    if engine.live_enabled or engine.closing:
        raise Rejected('请先暂停自动实盘，保持应用运行后再试单')
    if any(p['status'] == 'OPEN' for p in state['positions'].values()):
        raise Rejected('已有未结算持仓，请先等待官方结算')
    if inst['account']['pending'] or inst['account']['position'] or inst.get('executionRetry'):
        raise Rejected('已有策略订单、持仓或待重试机会，请先核对')
    if now < inst['account']['availableUs']:
        raise Rejected('等待上一笔资金释放')
    # Only signal timing and signal-specific indicators are irrelevant to a manual BUY.
    # At preview the chosen side is checked by _register, not the two-side summary.
    items = engine._execution_checks(state, inst, snap, now, budget=D(NOMINAL),
                                     order_id=order['id'] if order else None,
                                     manual_cap=order['cap'] if order else cap)
    ignored = {'entry', 'data', 'spot'}
    if not order:
        ignored.add('minimum')
    issues = readiness.failures([item for item in items if item['id'] not in ignored])
    if issues:
        raise Rejected('；'.join(issues))
    if snap['market']['endUs'] - now <= 5_000_000:
        raise Rejected('本场剩余不足或等于 5 秒，请等待下一场')
    if order and (order['configHash'] != inst['configHash'] or order['nominalAmount'] != NOMINAL
                  or order['attempt'] != 1 or order.get('retryContext') or order['id'] != engine.manual_authorized):
        raise Rejected('单次试单授权已失效')


def depth(engine, data):
    if set(data) - {'customCap'}:
        raise Rejected('只允许指定试单限价')
    custom = manual_depth.custom_price(data)
    with engine.lock:
        state = engine.store.read()
        inst = engine._active(state)
        strategy = engine.core.runtime.price_cap(state['bundles'][inst['contentHash']]['strategy']['definition'])
        snap, now = engine.feed.snapshot(), engine.clock()
    rows = [manual_depth.side_depth(snap, now, side, inst['config'], strategy, custom) for side in ('UP', 'DOWN')]
    for row in rows:
        row['message'] = manual_depth.REASONS[row['code']]
    return dict(atUs=now, market=(snap.get('market') or {}).get('slug'), rows=rows)


def candidate(engine, state, side, request_id, custom, snap, now, evidence):
    inst = engine._active(state)
    bundle = engine.core.validate(canonical(state['bundles'][inst['contentHash']]))
    strategy = str(engine.core.runtime.price_cap(bundle['strategy']['definition']))
    row = manual_depth.side_depth(snap, now, side, inst['config'], strategy, custom)
    evidence.update(row)
    cap = custom or strategy
    if row['code'] == 'custom_tick':
        error = Rejected(manual_depth.message(row))
        error.depth_code = row['code']
        raise error
    checks(engine, state, inst, snap, now, cap=cap)
    engine._require_account(state)
    if row['code'] in ('above_cap', 'empty', 'depth', 'headroom', 'fee', 'book'):
        error = Rejected(manual_depth.message(row))
        error.depth_code = row['code']
        raise error
    pending = dict(side=side, budget=NOMINAL, decisionUs=now, market=snap['market'], cap=cap)
    order = engine._register(state, inst, pending, snap['fee'], None, snap, now, manual_request=request_id)
    order.update(strategyCap=strategy, capMode=row['capMode'])
    bound = {k: order[k] for k in ('id', 'instanceId', 'market', 'session', 'configHash', 'side', 'cap', 'capMode', 'strategyCap',
                                    'clockGeneration', 'publicGeneration', 'bookGeneration', 'execution', 'budget')}
    bound.update(walletEpoch=state.get('walletEpoch', 0), owner=state.get('accountIdentity'))
    return order, digest(bound)


def preview(engine, data):
    if set(data) - {'side', 'customCap'} or data.get('side') not in ('UP', 'DOWN'):
        raise Rejected('请选择 UP 或 DOWN，最多指定本次试单限价')
    with engine.lock:
        engine.manual_ticket = None
        token = uuid4().hex
        failure = None
        with engine.store.transaction() as state:
            snap, now = engine.feed.snapshot(), engine.clock()
            evidence = dict(side=data['side'], capMode='custom' if 'customCap' in data else 'strategy')
            try:
                custom = manual_depth.custom_price(data)
                order, binding = candidate(engine, state, data['side'], token, custom, snap, now, evidence)
                outcome = 'ready'
            except Rejected as exc:
                failure = exc
                outcome = entry_audit.code(exc)
                if hasattr(exc, 'depth_code'):
                    outcome = exc.depth_code
                elif '自定义限价' in str(exc):
                    outcome = 'precision'
                elif '有效的新推送' in str(exc):
                    outcome = 'book'
                elif outcome == 'signal':
                    outcome = 'blocked'
            engine.store.event('MANUAL_PREVIEW', at_us=now, manualTest=True, outcome=outcome, **evidence)
        # Return the rejection only after the independent preview evidence is durable.
        if failure is not None:
            raise failure
        engine.manual_ticket = (token, time.monotonic() + TTL, order['side'], binding, custom)
        execution = order['execution']
        return dict(token=token, ttl=TTL, capMode=order['capMode'], strategyCap=order['strategyCap'],
                    bestAsk=evidence.get('bestAsk'), market=order['market']['slug'], side=order['side'],
                    endUs=order['market']['endUs'], cap=order['cap'], shares=execution['shares'],
                    budget=order['budget'], principal=execution['principal'], amountMode=order['amountMode'],
                    feeReserve=str(dec(order['budget']) - dec(execution['principal'])),
                    warnings=execution['minimumWarnings'], liquidity=order['liquidity']['message'])


def submit(engine, data):
    if set(data) != {'token', 'confirmation'} or data.get('confirmation') != CONFIRM:
        raise Rejected('请先审阅本单并输入“确认真实试单”')
    with engine.lock:
        ticket = engine.manual_ticket
        if not ticket or ticket[0] != data['token'] or time.monotonic() >= ticket[1]:
            raise Rejected('预检已过期或已使用，请核对订单记录后重新预检')
        engine.manual_ticket = None
        with engine.store.transaction() as state:
            order, binding = candidate(engine, state, ticket[2], ticket[0], ticket[4],
                                       engine.feed.snapshot(), engine.clock(), {})
            if binding != ticket[3] or time.monotonic() >= ticket[1]:
                raise Rejected('场次、账户、价格或签名金额变化，请重新预检')
            engine._record_intent(state, order, None)
        key = order['id']
        engine.manual_authorized = key
        try:
            engine.enqueue('submit', key)
        except Exception:
            engine.manual_authorized = None
            with engine.store.transaction() as state:
                engine._reject_send(state, state['orders'][key], 'SEND_GATE_REJECTED', ['试单未能排队，未发送'])
            raise
        return dict(orderId=key, queued=True)
