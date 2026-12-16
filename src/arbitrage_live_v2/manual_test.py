"""One reviewed FOK, independent of automatic strategy authorization and sizing."""
from __future__ import annotations

from decimal import Decimal as D
import time
from uuid import uuid4

from . import readiness
from .common import Rejected, canonical, dec, digest

NOMINAL = '1'
TTL = 30
CONFIRM = '确认真实试单'


def checks(engine, state, inst, snap, now, order=None):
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
                                     order_id=order['id'] if order else None)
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


def candidate(engine, state, side, request_id):
    if side not in ('UP', 'DOWN'):
        raise Rejected('请明确选择 UP 或 DOWN')
    inst = engine._active(state)
    snap, now = engine.feed.snapshot(), engine.clock()
    checks(engine, state, inst, snap, now)
    engine._require_account(state)
    bundle = engine.core.validate(canonical(state['bundles'][inst['contentHash']]))
    pending = dict(side=side, budget=NOMINAL, decisionUs=now, market=snap['market'],
                   cap=str(engine.core.runtime.price_cap(bundle['strategy']['definition'])))
    order = engine._register(state, inst, pending, snap['fee'], None, snap, now, manual_request=request_id)
    bound = {k: order[k] for k in ('id', 'instanceId', 'market', 'session', 'configHash', 'side', 'cap',
                                    'clockGeneration', 'publicGeneration', 'execution', 'budget')}
    bound.update(walletEpoch=state.get('walletEpoch', 0), owner=state.get('accountIdentity'))
    return order, digest(bound)


def preview(engine, data):
    if set(data) != {'side'}:
        raise Rejected('试单仅允许选择方向')
    with engine.lock:
        engine.manual_ticket = None
        state = engine.store.read()
        token = uuid4().hex
        order, binding = candidate(engine, state, data['side'], token)
        engine.manual_ticket = (token, time.monotonic() + TTL, order['side'], binding)
        execution = order['execution']
        return dict(token=token, ttl=TTL, market=order['market']['slug'], side=order['side'],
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
            order, binding = candidate(engine, state, ticket[2], ticket[0])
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
