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


def test_custom_cap_only_for_reviewed_direction_and_multilevel_fok(env):
    from arbitrage_live_v2.audit_history import report
    import json
    instance = setup(env)
    before = env.store.read()['instances'][instance]
    book = env.feed.value['books']['DOWN']
    book.update(asks=[['0.54', '1000'], ['0.52', '0.5'], ['0.53', '1.4']], minOrderSize='5')
    window = dict(startUs=START, endUs=START+300000000, view='order')
    assert manual.depth(env.engine, {})['rows'][1]['code'] == 'above_cap'
    with pytest.raises(Rejected, match='最低卖价高于限价'):
        manual.preview(env.engine, dict(side='DOWN'))
    with pytest.raises(Rejected, match='累计深度不足'):
        manual.preview(env.engine, dict(side='DOWN', customCap='0.52'))
    p = manual.preview(env.engine, dict(side='DOWN', customCap='0.53'))
    assert p['capMode'] == 'custom' and p['cap'] == '0.53' and p['shares'] == '1.8867'
    assert D(p['strategyCap']) == D('.5') and p['warnings']
    row = manual.depth(env.engine, dict(customCap='0.53'))['rows'][1]
    assert row['availableShares'] == '1.9' and row['eligibleLevels'] == 2 and row['code'] == 'passed'
    events = report(env.store, window)['slots'][0]['events']
    assert [e['previewDepth']['code'] for e in events] == ['above_cap','depth','passed']
    assert events[0]['previewDepth']['availableShares'] == '0' and events[2]['previewDepth']['bestAsk'] == '0.52'
    assert all(e['manualTest'] and e['side'] == 'DOWN' for e in events)
    assert p['token'] not in json.dumps(events) and not env.transport.prepares
    data = dict(token=p['token'], confirmation=manual.CONFIRM)
    with pytest.raises(Rejected):
        manual.submit(env.engine, dict(data, customCap='0.90'))
    key = send(env, data)
    assert env.transport.posts == 1
    order = env.store.read()['orders'][key]
    assert order['cap'] == '0.53' and order['capMode'] == 'custom' and D(order['strategyCap']) == D('.50')
    assert order['sendLiquidity']['eligibleLevels'] == 2
    assert env.store.read()['instances'][instance]['configHash'] == before['configHash']
    assert manual.depth(env.engine, {})['rows'][1]['code'] == 'above_cap'


@pytest.mark.parametrize('bad', ['0.501','0.001','0','1.00','1e-1','NaN',None,True,0.51,''])
def test_custom_price_rejects_bad_tick_or_input_without_reusing_old_preview(env, bad):
    setup(env)
    data = preview(env)
    with pytest.raises(Rejected, match='限价'):
        manual.preview(env.engine, dict(side='DOWN',customCap=bad))
    with pytest.raises(Rejected):
        manual.submit(env.engine, data)
    assert not env.transport.prepares and not env.store.read()['orders']


def test_reviewed_lower_price_is_used_after_signing(env):
    setup(env)
    p = manual.preview(env.engine, dict(side='UP',customCap='0.40'))
    prepare = env.transport.prepare
    def changed(order):
        assert order['cap'] == '0.40'
        env.feed.value['books']['UP']['asks'] = [['.41', '1000']]
        return prepare(order)
    env.transport.prepare = changed
    key = send(env, dict(token=p['token'],confirmation=manual.CONFIRM))
    assert env.transport.prepares == 1 and not env.transport.posts
    assert env.store.read()['orders'][key]['status'] == 'REJECTED'


def test_manual_depth_respects_saved_headroom_and_stale_books(env):
    setup(env, depthHeadroomEnabled=True, maxDepthUsagePct='80')
    env.feed.value['books']['UP']['asks'] = [['.48','2.1']]
    env.feed.value['books']['DOWN']['receivedUs'] = START
    up, down = manual.depth(env.engine, {})['rows']
    assert up['code'] == 'headroom' and D(up['requiredShares']) == D('2.5')
    assert down['code'] == 'book' and 'bestAsk' not in down
    with pytest.raises(Rejected, match='DOWN缺少'):
        manual.preview(env.engine, dict(side='UP'))
    env.feed.value['books']['DOWN']['receivedUs'] = env.engine.clock()
    with pytest.raises(Rejected, match='盘口余量'):
        manual.preview(env.engine, dict(side='UP'))
    assert not env.transport.posts


def test_manual_total_depth_and_custom_price_obey_budget_and_global_risk(env):
    activate(env)
    env.engine.sync_wallet()
    env.feed.value['books']['DOWN']['asks'] = [['0.56','1'],['0.57','2']]
    row = manual.depth(env.engine,dict(customCap='0.57'))['rows'][1]
    assert row['code']=='passed' and D(row['requiredBudget'])==1 and D(row['availableBudget'])>1
    p = manual.preview(env.engine,dict(side='DOWN',customCap='0.57'))
    assert p['amountMode']=='total' and D(p['budget'])==1
    with env.store.transaction() as s:
        s['wallet']['balance']='0.99'
    with pytest.raises(Rejected):
        manual.submit(env.engine,dict(token=p['token'],confirmation=manual.CONFIRM))
    assert not env.transport.posts
