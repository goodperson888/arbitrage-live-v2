"""One-off order tests. All accounts, feeds and replies are synthetic."""
from decimal import Decimal as D
from copy import deepcopy

import pytest

from arbitrage_live_v2 import manual_test as manual
from arbitrage_live_v2.common import Rejected
from conftest import START, activate, drain, fill


def setup(env, **options):
    instance = activate(env, 'martin11')
    env.engine.configure(dict(amountMode='principal', **options))
    env.engine.sync_wallet()
    return instance


def preview(env, side='UP'):
    p = manual.preview(env.engine, dict(side=side))
    assert p['principal'] == '1.00' and D(p['budget']) > 1
    return dict(token=p['token'], confirmation=manual.CONFIRM)


def send(env, data):
    result = manual.submit(env.engine, data)
    drain(env.engine)
    return result['orderId']


@pytest.mark.parametrize('won', [True, False])
def test_isolated_manual_trade_and_global_risk(env, won):
    instance = setup(env)
    with env.store.transaction() as s:
        s['instances'][instance]['account'].update(step=7, cyclePnl='-7', cycleInvested='7', cycleTrades=3)
    before = env.store.read()['instances'][instance]['account']
    data = preview(env)
    assert not env.store.read()['orders'] and not env.transport.prepares
    key = send(env, data)
    assert env.transport.posts == 1 and not env.engine.live_enabled
    with pytest.raises(Rejected):
        send(env, data)
    order = env.store.read()['orders'][key]
    assert order['manualTest'] and order['status'] == 'ACKNOWLEDGED'
    assert order['nominalAmount'] == '1' and order['attempt'] == 1
    env.engine.apply_report(key, dict(terminal=True, originalQuantity='2', fills=[fill()]))
    s = env.store.read()
    assert s['instances'][instance]['account'] == before
    assert env.engine.exposure(s) == D('.8336')
    env.engine.sync_wallet()
    with pytest.raises(Rejected, match='持仓'):
        preview(env)
    with pytest.raises(Rejected, match='手动试单'):
        env.engine.enable('开启真实交易')
    snap = deepcopy(env.feed.value)
    snap['labels'] = {snap['market']['marketId']:dict(winner='UP' if won else 'DOWN',
        receivedUs=START+301000000, source='CLOB tokens.winner', conditionId=snap['market']['conditionId'])}
    env.engine.tick(snap, START+360000000)
    s = env.store.read()
    assert s['positions'][key]['manualTest'] and s['positions'][key]['status'] == 'RESOLVED'
    assert D(s['pnl']) == D('1.1664' if won else '-.8336')
    assert list(s['daily'].values()) == [s['pnl']]
    assert s['instances'][instance]['account'] == before and not s['cycles']


@pytest.mark.parametrize('change', ['enable','pause','market','expiry','allowance','clock','wallet','price','config','tamper','confirmation','process'])
def test_review_bound_to_approved_trade(env, monkeypatch, change):
    setup(env)
    data = preview(env)
    if change == 'enable':
        env.engine.enable('开启真实交易')
    elif change == 'pause':
        env.engine.pause()
    elif change == 'market':
        env.feed.value['market']['marketId'] = 'other'
    elif change == 'expiry':
        monkeypatch.setattr(manual.time, 'monotonic', lambda: 10**12)
    elif change == 'allowance':
        with env.store.transaction() as s:
            s['wallet']['allowance'] = '0'
    elif change == 'clock':
        env.feed.value['feed']['timeSync']['status'] = 'unsynced'
    elif change == 'wallet':
        with env.store.transaction() as s:
            env.engine._invalidate_wallet(s)
        env.engine.sync_wallet()
    elif change == 'price':
        env.feed.value['books']['UP']['asks'] = [['.99','10']]
    elif change == 'config':
        env.engine.configure(dict(maxOrder='3'))
    elif change == 'tamper':
        data['amount'] = 999
    elif change == 'confirmation':
        data['confirmation'] = '开启真实交易'
    elif change == 'process':
        env.engine.allow_live = False
    with pytest.raises(Rejected):
        send(env, data)
    assert not env.transport.posts and not env.store.read()['orders']


@pytest.mark.parametrize('failure', ['unknown','depth','rejected'])
def test_no_resubmit_or_strategy_feedback(env, failure):
    instance = setup(env, fokRetryEnabled=True)
    before = env.store.read()['instances'][instance]['account']
    if failure == 'unknown':
        env.transport.fail_submit = True
    elif failure == 'depth':
        prepare = env.transport.prepare
        def changed(order):
            env.feed.value['books']['DOWN']['asks'] = []
            return prepare(order)
        env.transport.prepare = changed
    else:
        def reject(order):
            env.transport.posts += 1
            return dict(rejected=True, code='fok_not_filled')
        env.transport.submit = reject
    key = send(env, preview(env, 'DOWN'))
    s = env.store.read()
    assert s['instances'][instance]['account'] == before and not s['instances'][instance].get('executionRetry')
    assert env.transport.posts == (0 if failure == 'depth' else 1)
    assert s['orders'][key]['status'] == ('UNKNOWN' if failure == 'unknown' else 'REJECTED')
    assert bool(env.engine.reserves(s)) == (failure == 'unknown')
    if failure == 'unknown':
        env.engine.sync_wallet()
        with pytest.raises(Rejected, match='未决'):
            preview(env)


def test_outside_strategy_window_and_inclusive_mode(env):
    activate(env)
    env.engine.sync_wallet()
    env.feed.value['market']['endUs'] = env.engine.clock() + 20_000_000
    p = manual.preview(env.engine, dict(side='UP'))
    assert p['amountMode'] == 'total' and D(p['budget']) == 1 and D(p['principal']) < 1
    key = send(env, dict(token=p['token'], confirmation=manual.CONFIRM))
    assert env.store.read()['orders'][key]['status'] == 'ACKNOWLEDGED'
    assert not env.engine.live_enabled


def test_restart_does_not_replay_manual_intent(env, monkeypatch):
    from arbitrage_live_v2.engine import Engine
    setup(env)
    data = preview(env)
    monkeypatch.setattr(env.engine, 'enqueue', lambda *args: None)
    key = send(env, data)
    assert env.store.read()['orders'][key]['status'] == 'INTENT'
    restored = Engine(env.store, env.core, env.feed, transport=env.transport,
                      allow_live=True, clock=env.engine.clock)
    try:
        assert env.store.read()['orders'][key]['status'] == 'REJECTED'
        with pytest.raises(Rejected):
            manual.submit(restored, data)
        assert not env.transport.posts and not restored.live_enabled
    finally:
        restored.close()
