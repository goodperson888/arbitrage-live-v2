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


def example(env, *, legacy=True, settle=True, size="2.0833", price=".48", winner="UP"):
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
    trade = SimpleNamespace(size=size, price=price, id='fixture', transaction_hash='mock', status='CONFIRMED')
    report = dict(terminal=True, originalQuantity='1.1111', fills=[settlement(trade, o)])
    env.engine.apply_report(key, report)
    if settle:
        with env.store.transaction() as s:
            label = dict(winner=winner, receivedUs=START+360000000, source='CLOB tokens.winner',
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


@pytest.mark.parametrize('size,blocked', [('2.083333', False), ('2.083334', True)])
def test_legacy_loss_precision_and_review_entry(env, size, blocked):
    key, instance, _ = example(env, size=size, winner='DOWN')
    before = env.store.read()
    row = env.engine.state()['orders'][0]
    assert round(D(row['confirmedCost']), 4) == D('1.0260')
    assert round(D(row['confirmedQuantity']), 4) == D('2.0833')
    assert before['positions'][key]['won'] is False
    assert before['halted'] == fee_review.HALT
    assert env.store.read() == before
    if blocked:
        assert 'feeReview' not in row and row['feeReviewBlock']['code'] == 'principal'
        assert '1.00000032' in row['feeReviewBlock']['message']
        with pytest.raises(Rejected):
            fee_review.request(env.engine, dict(orderId=key, confirmation=fee_review.CONFIRM))
        assert env.store.read() == before
    else:
        assert 'feeReviewBlock' not in row and row['feeReview']['settled']
        fee_review.request(env.engine, dict(orderId=key, confirmation=fee_review.CONFIRM,
                                            fingerprint=row['feeReview']['fingerprint']))
        drain(env.engine)
        state = env.store.read()
        assert state['halted'] is None and state['pnl'] == before['pnl']
        assert state['instances'][instance] == before['instances'][instance]
    assert env.transport.posts == 1 and not env.engine.live_enabled


@pytest.mark.parametrize('field,code', [('accountIdentity', 'identity'), ('prepared', 'evidence'),
                                       ('feeReserve', 'plan'), ('remoteId', 'remote')])
def test_unavailable_review_has_safe_reason(env, field, code):
    key, _, _ = example(env, winner='DOWN')
    with env.store.transaction() as s:
        s['orders'][key][field] = '0.01' if field == 'feeReserve' else None
    row = env.engine.state()['orders'][0]
    assert 'feeReview' not in row and row['feeReviewBlock']['code'] == code
    assert WALLET not in str(row['feeReviewBlock'])
    assert env.store.read()['halted'] == fee_review.HALT


@pytest.mark.parametrize('remote_diff', [False, True])
def test_legacy_price_times_size_decimal_tail(env, remote_diff):
    key, _, report = example(env, size='2.083334', price='0.4799998464000492', winner='DOWN')
    before = env.store.read()
    row = env.engine.state()['orders'][0]
    assert row['confirmedCost'] == '1.0260000000000001000328'
    assert before['halted'] == fee_review.HALT
    assert 'feeReview' in row, row.get('feeReviewBlock')
    ticket = row['feeReview']
    assert ticket['settled'] and ticket['principal'] == '1.0000000000000001000328'
    assert D(ticket['principalTail']) == D('1.000328e-16')
    if remote_diff:
        report['fills'][0]['principal'] = '1.00'
    fee_review.request(env.engine, dict(orderId=key, confirmation=fee_review.CONFIRM,
                                        fingerprint=ticket['fingerprint']))
    drain(env.engine)
    after = env.store.read()
    assert after['halted'] == (fee_review.HALT if remote_diff else None)
    assert ('feeReviewed' in after['orders'][key]) == (not remote_diff)
    assert after['orders'][key]['confirmedCost'] == row['confirmedCost']
    for field in ('positions', 'fills', 'instances', 'daily', 'cycles', 'pnl'):
        assert after[field] == before[field]
    assert env.transport.posts == 1 and not env.engine.live_enabled
    env.store.verify_events()


@pytest.mark.parametrize('step,status', [('order', 404), ('trade_id', 401), ('trade_market', 429),
                                         ('balance', 403), ('orders', 400)])
def test_review_failure_is_attributed_to_this_read(env, step, status):
    from arbitrage_live_v2 import audit_history, diagnostics
    from arbitrage_live_v2.transport import VenueTransport
    from conftest import NOW
    pytest.importorskip('polymarket')
    from polymarket._internal.actions.account import parse_open_order
    from polymarket.errors import RequestRejectedError

    key, _, _ = example(env, size='2.083334', price='0.4799998464000492', winner='DOWN')
    before = env.store.read()
    order = before['orders'][key]
    data = dict(orderId=key, confirmation=fee_review.CONFIRM,
                fingerprint=fee_review.candidate(before, order)['fingerprint'])

    def reject():
        raise RequestRejectedError('SENSITIVE_FIXTURE', status=status, code='SENSITIVE_FIXTURE')

    def get_order(**kwargs):
        if step == 'order':
            return parse_open_order(None, order_id='SENSITIVE_FIXTURE')
        return SimpleNamespace(asset_id=order['tokenId'], market=order['market']['conditionId'],
                               side='BUY', maker_address=WALLET, original_size='1.1111', size_matched='2.083334')

    def pages(**filters):
        def iterate():
            if ('id' in filters) == (step == 'trade_id'):
                reject()
            yield from ()
        return SimpleNamespace(iter_items=iterate)

    if step in ('balance', 'orders'):
        setattr(env.transport, 'wallet' if step == 'balance' else 'open_orders', reject)
    else:
        sdk = SimpleNamespace(get_order=get_order, list_account_trades=pages)
        env.transport.reconcile = VenueTransport(environ={}, client=sdk).reconcile
    fee_review.request(env.engine, data)
    drain(env.engine)
    after = env.store.read()
    note = after['orders'][key]['reconciliation']
    history = audit_history.report(env.store, dict(startUs=START, endUs=START + audit_history.SLOT, view='order'))
    event = next(e for e in history['slots'][0]['events'] if e.get('code') == 'fee_review_failed')
    recent = diagnostics.report(env.engine)['recentReviews'][0]
    errors = diagnostics.report(env.engine)['recentErrors']
    assert len(errors) == 1 and errors[0]['area'] == 'review_fee' and errors[0]['stage'] == step
    assert errors[0]['httpStatus'] == status and errors[0]['records'] == 1
    assert 'SENSITIVE_FIXTURE' not in str(errors)
    for row in (note, event, recent):
        assert row['stage'] == step and row['httpStatus'] == status
        assert row['errorType'] == 'RequestRejectedError' and str(status) in row['message']
        assert '拒单' not in row['message']
    assert note['atUs'] == recent['atUs'] == NOW and event['time'] == audit_history._time(NOW)
    assert 'SENSITIVE_FIXTURE' not in str([env.store.events(), history, recent, note])
    assert WALLET not in str([history, recent, note])
    assert after['halted'] == fee_review.HALT and not env.engine.live_enabled and env.transport.posts == 1
    assert after['orders'][key]['status'] == 'FILLED'
    for field in ('positions', 'fills', 'instances', 'daily', 'cycles', 'pnl'):
        assert after[field] == before[field]
    env.store.verify_events()


def test_review_queue_and_duplicate_click(env):
    from threading import Event
    key, _, _ = example(env)
    ticket = env.engine.state()['orders'][0]['feeReview']
    data = dict(orderId=key, confirmation=fee_review.CONFIRM, fingerprint=ticket['fingerprint'])
    waiting = Event()
    env.engine.read_pool.submit(waiting.wait, 5)
    try:
        fee_review.request(env.engine, data)
        assert env.engine.state()['orders'][0]['reconciliation']['code'] == 'fee_review_queued'
        with pytest.raises(Rejected, match='正在复核'):
            fee_review.request(env.engine, data)
    finally:
        waiting.set()
    drain(env.engine)
    assert env.engine.state()['orders'][0]['reconciliation']['code'] == 'fee_reviewed'
    assert env.transport.posts == 1 and not env.engine.live_enabled


@pytest.mark.parametrize('code', ['fee_review_queued', 'fee_review_running', 'reviewing'])
def test_restart_interrupted_review_keeps_halt_and_ticket(env, code):
    from arbitrage_live_v2.engine import Engine
    key, _, _ = example(env, winner='DOWN')
    ticket = env.engine.state()['orders'][0]['feeReview']
    with env.store.transaction() as state:
        state['orders'][key]['reconciliation'] = dict(code=code, status='running')
    env.engine.close()
    env.engine = Engine(env.store, env.core, env.feed, transport=env.transport)
    row = env.engine.state()['orders'][0]
    assert row['reconciliation']['code'] == 'fee_review_interrupted'
    assert row['feeReview'] == ticket and env.store.read()['halted'] == fee_review.HALT
    assert env.transport.posts == 1 and not env.engine.live_enabled
    env.store.verify_events()
