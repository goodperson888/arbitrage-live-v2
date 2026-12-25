import json
from decimal import Decimal
from threading import Thread
from urllib.request import build_opener, ProxyHandler

import pytest
from arbitrage_live_v2 import audit_history, entry_motion, entry_audit
from arbitrage_live_v2.server import make_server
from conftest import NOW, START, activate, fill, placed, snapshot

S = 1_000_000


def frame(at, price):
    snap = snapshot(now=at)
    snap['feed']['spot']['price'] = price
    snap['books']['DOWN']['asks'] = [['.49', '30'], ['.50', '5'], ['.51', '1000']]
    return snap


def test_down_replay_no_lookahead_and_tick_depth():
    trail = entry_motion.Trail()
    for i, price in enumerate([49469.38]*9 + [49467, 49451.26]):
        at = NOW+(i-10)*S
        snap = frame(at, price)
        if i == 10:
            snap['books']['DOWN']['asks'][0] = ['.48', '10']
        trail.sample(snap, at, 'one', '.499999999999999999')
    result = trail.describe('DOWN', NOW)
    assert result['group'] == '强顺势' and result['cap'] == .49 and result['depth'] == 10
    assert trail.describe('UP', NOW)['group'] == '强逆势'
    windows = result['windows']
    assert windows['1']['btcDelta'] == -15.74 and windows['1']['signedBps'] > 0
    for key in ('3', '5', '10'):
        assert windows[key]['btcDelta'] == -18.12
        assert windows[key]['askDelta'] == -.01 and windows[key]['depthDelta'] == -20
    trail.sample(frame(NOW+S, 49470), NOW+S, 'one', '.499999999999999999')
    assert trail.describe('DOWN', NOW+S)['group'] == '短期反转'
    assert result['group'] == '强顺势' and trail.describe('DOWN', NOW) is None


@pytest.mark.parametrize('change', ['clock', 'market', 'subscription', 'instance', 'disconnect', 'gap', 'stale'])
def test_never_bridge_gaps_or_stale_quotes(change):
    trail = entry_motion.Trail()
    for n in range(3):
        at = NOW+(n-3)*S
        trail.sample(frame(at, 50000), at, 'one', '.50')
    now = NOW+S if change == 'gap' else NOW
    snap = frame(now, 50020)
    if change == 'clock':
        snap['feed']['timeSync']['generation'] = 3
    elif change == 'market':
        snap['market']['marketId'] = 'another'
    elif change == 'subscription':
        snap['feed']['bookGeneration'] = 4
    elif change == 'disconnect':
        snap['health']['binance'] = dict(lastFailureUs=now-20)
    elif change == 'stale':
        snap['feed']['spot']['sourceUs'] -= 3*S
        snap['books']['UP']['receivedUs'] = now+100
    trail.sample(snap, now, 'two' if change == 'instance' else 'one', '.50')
    result = trail.describe('UP', now)
    assert result['group'] == '缺测'
    assert all(v['btcDelta'] is None and v['askDelta'] is None for v in result['windows'].values())


def test_actual_fills_settlement_and_http(env):
    owner, key = placed(env, 'martin11')
    order = env.store.read()['orders'][key]
    assert order['orderType'] == 'FOK' and order['comparisonEvidence']['entryMotion']['group'] == '缺测'
    assert env.engine.state()['entryMotion']['atUs'] == NOW
    receipt = dict(terminal=True, fills=[fill('first', '1'), fill('second', '1')], originalQuantity='2')
    for _ in range(2):
        env.engine.apply_report(key, receipt)
    assert entry_motion.report(env.store.path, owner)['recent'][0]['status'] == '已成交待结算'
    snap = env.feed.snapshot()
    market = snap['market']
    snap['labels'] = {market['marketId']: dict(source='CLOB tokens.winner', receivedUs=START+301*S,
                                              conditionId=market['conditionId'], winner='UP')}
    env.engine.tick(snap, START+360*S)
    server = make_server(env.engine, port=0)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with build_opener(ProxyHandler({})).open(
                f'http://127.0.0.1:{server.server_port}/api/entry-motion?instance={owner}', timeout=3) as r:
            report = json.load(r)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)
    assert report['count'] == 1
    group, = (g for g in report['groups'] if g['live'])
    assert group['live'] == group['settled'] == group['wins'] == group['fills'] == 1
    assert Decimal(group['pnl']) == Decimal('1.1664')
    assert entry_motion.report(env.store.path, 'other')['count'] == 0
    env.store.verify_events()


def test_first_opportunity_retries_and_no_fills_do_not_change_wins():
    events = []
    for n in range(6):
        motion = dict(version=1, side='UP', group='弱顺势', atUs=NOW+n*S, windows={}, secret='hidden')
        data = dict(mode='observe' if n == 0 else 'live', instanceId='a', marketId=str(n),
                    decisionId=str(n), entryMotion=motion)
        events.append(('RESIZE_REJECTED' if n == 1 else 'ATTEMPT', data))
        if n == 2:
            events.extend([('ORDER_UNKNOWN', data), ('ORDER_ACK', data)])
        if n >= 3:
            events.extend([('ATTEMPT', data), ('FILL_CONFIRMED', data), ('OFFICIAL_SETTLEMENT',
                           dict(data, winner='DOWN' if n < 5 else 'UP', pnl='-2' if n < 5 else '1.2'))])
    report = entry_motion.summarize(events, 'a')
    assert report['count'] == 6 and 'hidden' not in str(report)
    group, = (g for g in report['groups'] if g['live'])
    assert group == dict(group='弱顺势', live=5, observe=1, fills=3, settled=3, wins=1,
                         pnl='-2.8', maxLossStreak=2)


@pytest.mark.parametrize('local', [True, False])
def test_reject_stages_keep_decision_motion_and_no_step(env, monkeypatch, local):
    owner = activate(env, sizing='martin11', live=True)
    monkeypatch.setattr(env.engine, 'enqueue', lambda *args: None)
    for i in range(-3, 1):
        at = NOW+i*S
        snap = frame(at, 102+.02*i)
        if i:
            snap['books']['UP']['asks'] = [['.51', '80']]
        env.engine.tick(snap, at)
    order, = env.store.read()['orders'].values()
    if local:
        env.feed.value['books']['UP']['asks'] = [['.53', '20']]
    else:
        env.transport.submit = lambda req: dict(rejected=True, code='fok_not_filled')
    env.engine._submit(order['id'])
    raw = entry_audit.public_report(env.store)['executionResults'][0]
    assert raw['entryMotion']['group'] == '强顺势'
    assert raw['entryMotion']['bestAsk'] == .4 and raw['orderType'] == 'FOK'
    assert raw['rejectStage'] == ('SIGN_GATE_REJECTED' if local else 'ORDER_ACK')
    if local:
        assert raw['localDepth']['bestAsk'] == '0.53' and 'submittedUs' not in raw
    else:
        assert raw['rejectionCode'] == 'fok_not_filled' and raw['submittedUs'] == NOW
    row = audit_history._event(NOW, raw['rejectStage'], env.store.control_events((raw['rejectStage'],), 1)[0]['details'], None)
    assert row['entryMotion'] == raw['entryMotion'] and row['rejectStage'] == raw['rejectStage']
    result = entry_motion.report(env.store.path, owner)
    assert result['count'] == 1
    assert result['recent'][0]['status'] == ('签名前拦截' if local else 'FOK 未整单成交')
    assert env.store.read()['instances'][owner]['account']['step'] == 0


def test_failure_of_optional_sampling_never_blocks_order(env, monkeypatch):
    def fail(*args):
        raise ValueError('bad telemetry')
    monkeypatch.setattr(env.engine.motion, 'sample', fail)
    owner, key = placed(env)
    assert env.transport.posts == 1
    assert 'entryMotion' not in env.store.read()['orders'][key]['comparisonEvidence']
    assert entry_motion.report(env.store.path, owner)['count'] == 0


def test_resize_counts_without_order_and_cannot_leak_arbitrary_text(env):
    owner = activate(env, live=True)
    env.feed.value['books']['UP']['asks'] = [['.4', '3']]
    env.engine.tick(now=NOW)
    assert not env.transport.posts and not env.store.read()['orders']
    row, = entry_motion.report(env.store.path, owner)['recent']
    assert row['status'] == '扩额不足' and row['pnl'] is None
    row['windows']['3']['btcDelta'] = 'SENSITIVE'
    row['unsafe'] = 'SENSITIVE'
    public = entry_audit.execution_facts(dict(entryMotion=row, orderType='SENSITIVE'))
    assert 'SENSITIVE' not in str(public)
    assert public['entryMotion']['windows']['3']['btcDelta'] is None
