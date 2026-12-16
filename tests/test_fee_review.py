"""Synthetic BUY confirmations and temporary ledgers only."""
from copy import deepcopy
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from arbitrage_live_v2 import amounts, fee_review, recovery, order_rules
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.pricing import fee_per_share
from arbitrage_live_v2.trade_reconciliation import settlement
from conftest import START, drain
from test_manual_test import setup, manual, send

WALLET = '0x' + '1'*40


def example(env, *, legacy=True, settle=True):
    instance = setup(env)
    env.feed.value['fee']['rate'] = '.05'
    env.feed.value['books']['UP']['asks'] = [['.48', '47298.57']]
    p = manual.preview(env.engine, dict(side='UP', customCap='0.9'))
    assert p['budget'] == '1.06' and p['shares'] == '1.1111'
    key = send(env, dict(token=p['token'], confirmation=manual.CONFIRM))
    with env.store.transaction() as s:
        o = s['orders'][key]
        if legacy:
            o.update(amountPolicyVersion=1, budget='1.02', feeReserve='0.02', reserve='1.02')
            o['execution'].update(amountPolicyVersion=1, budget='1.02', feeReserve='0.02')
        o.update(accountIdentity=recovery.identity(WALLET, WALLET), prepared=dict(
            maker=WALLET, signer=WALLET, makerAmount='1000000', takerAmount='1111100', orderType='FOK'))
        s['accountIdentity'] = o['accountIdentity']
    trade = SimpleNamespace(size='2.0833', price='.48', id='fixture', transaction_hash='mock', status='CONFIRMED')
    report = dict(terminal=True, originalQuantity='1.1111', fills=[settlement(trade, o)])
    env.engine.apply_report(key, report)
    if settle:
        with env.store.transaction() as s:
            label = dict(winner='UP', receivedUs=START+360000000, source='CLOB tokens.winner',
                         conditionId=o['market']['conditionId'])
            env.engine._settle(s, {o['market']['marketId']: label}, START+360000000)
    proof = recovery.AccountProof(o['accountIdentity'], o['accountIdentity'], WALLET, 0)
    env.engine._identity = lambda: proof
    env.transport.report = report
    return key, instance, report


def test_price_improvement_more_shares_no_halt(env):
    key, instance, _ = example(env, legacy=False)
    state = env.store.read()
    assert state['halted'] is None and state['orders'][key]['status'] == 'FILLED'
    assert D(state['positions'][key]['cost']) == D('1.025984')
    assert state['instances'][instance]['account']['step'] == 0
    assert state['orders'][key]['reserve'] == '0' and env.transport.posts == 1


@pytest.mark.parametrize('bad', ['remote', 'timeout', 'identity', 'different_halt', 'pending', 'price', 'principal', 'stale', None])
def test_legacy_fee_only_review(env, bad):
    key, instance, report = example(env, settle=bad != 'pending')
    before = env.store.read()
    assert before['halted'] == fee_review.HALT
    info = env.engine.state()['orders'][0]['feeReview']
    assert info['settled'] == (bad != 'pending')
    data = dict(orderId=key, fingerprint=info['fingerprint'], confirmation=fee_review.CONFIRM)
    with pytest.raises(Rejected):
        fee_review.request(env.engine, dict(data, confirmation=''))
    if bad == 'remote':
        report['fills'][0]['fee'] = '.02'
    elif bad == 'timeout':
        env.transport.reconcile = lambda _: (_ for _ in ()).throw(TimeoutError())
    elif bad == 'identity':
        env.engine._identity = lambda: None
    elif bad == 'different_halt':
        with env.store.transaction() as s:
            s['halted'] = 'another reason'
    elif bad in ('price', 'principal'):
        with env.store.transaction() as s:
            f = next(iter(s['fills'].values()))
            f['worstPrice' if bad == 'price' else 'principal'] = '1.01'
        assert not fee_review.candidate(env.store.read(), before['orders'][key])
    elif bad == 'stale':
        def change(_):
            with env.store.transaction() as s:
                s['walletEpoch'] += 1
            return deepcopy(report)
        env.transport.reconcile = change
    if bad in ('identity', 'different_halt', 'pending', 'price', 'principal'):
        with pytest.raises(Rejected):
            fee_review.request(env.engine, data)
    else:
        fee_review.request(env.engine, data)
        drain(env.engine)
    state = env.store.read()
    assert bool(state['halted']) == bool(bad), state['orders'][key].get('reconciliation')
    assert not env.engine.live_enabled and env.transport.posts == 1
    assert state['instances'][instance] == before['instances'][instance]
    for k in ('positions', 'pnl', 'cycles', 'daily', 'config'):
        assert state[k] == before[k]
    if not bad:
        assert state['orders'][key]['feeReviewed']['operatorConfirmed']
        with pytest.raises(Rejected):
            fee_review.request(env.engine, data)
        env.store.verify_events()


@pytest.mark.parametrize('exponent', ['0', '.5', '1', '1.5', '2', '4'])
def test_fee_per_dollar_bound(exponent):
    fee = dict(rate='.05', exponent=exponent, tickSize='.01')
    for cap in ('.1', '.5', '.9'):
        plan = amounts.plan('1024', cap, fee)
        for p in (D('.000001'), D('.01'), D('.10'), D('.25'), D('.333333'), D('.48'), D(cap)):
            if p <= D(cap):
                assert D(1024)/p * fee_per_share(p, D('.05'), D(exponent)) <= D(plan['feeReserve'])


def test_total_keeps_budget_and_does_not_change_theory():
    fee = dict(rate='.05', exponent='1', tickSize='.01')
    levels = [['.88', '12000']]
    q = amounts.quote(levels, '1', '.9', fee, dict(amountMode='total'))
    rules = order_rules.constraints(fee, dict(minOrderSize='1'))
    assert D(order_rules.check('1', '.9', q, rules)['principal']) == D('.95')
    assert D(q['principal']) + D(q['fee']) == D(q['cost'])
    with pytest.raises(Rejected):
        order_rules.check('1', '.9', dict(q, signingPrincipal='.99'), rules)
    assert D(amounts.quote_budget(levels, '1', '.9', rate='.05', exponent=1)['principal']) > D('.95')
