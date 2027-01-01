"""Offline reproductions of the S351 H2 settlement and local-book races."""
import asyncio
import threading

import pytest

from arbitrage_live_v2 import audit_history, client_comparison, entry_motion, marketdata
from arbitrage_live_v2.cli import Worker
from conftest import NOW, START, drain, fill, snapshot
from test_application_clock import Time
from test_t121 import activate_t121

SECOND = 1_000_000


def start(env, **options):
    iid = activate_t121(env, uid='T121_S351_H2')
    engine = env.engine
    engine.configure(dict(amountMode='principal', **options))
    engine.sync_wallet()
    engine.enable('开启真实交易')  # conftest.MockTransport only
    with env.store.transaction() as state:
        a = state['instances'][iid]['account']
        a['seenTrigger'] = 'fixture-market'
        assert env.core.t121.open_window(a, 'DOWN', 2, START)
    return iid


def advance(env, now, ask='.40', *, refresh=False, settled=False):
    v = snapshot(now=now)
    v['data'] = env.feed.value['data']
    v['books']['DOWN']['asks'] = [[ask, '10000']]
    if settled:
        v['market'].update(marketId='second', startUs=START+300*SECOND, endUs=START+600*SECOND,
                           slug='btc-updown-5m-1800000300')
        v['labels'] = {'fixture-market': dict(winner='UP', receivedUs=START+373*SECOND,
                         source='CLOB tokens.winner', conditionId=v['market']['conditionId'])}
    env.feed.value = v
    env.engine.clock = env.transport.clock = lambda: now
    if refresh:
        env.engine.sync_wallet()
    env.engine.tick()
    drain(env.engine)


@pytest.mark.parametrize('step,mode', [(0,'custom'), (2,'auto')])
def test_first_book_after_loss_waits_for_wallet_then_uses_fresh_quote(env, step, mode):
    iid = start(env, capitalMode=mode)
    with env.store.transaction() as state:
        state['instances'][iid]['account'].update(step=step, cycleTrades=step)
    advance(env, NOW)
    oid = next(iter(env.store.read()['orders']))
    quantity = str(2.5 * (2**step))
    env.engine.apply_report(oid, dict(terminal=True, fills=[fill(quantity=quantity)], originalQuantity=quantity))
    t = START+373*SECOND
    with env.store.transaction() as state:
        state['lastTickUs'] = t-SECOND
        state['instances'][iid]['account']['seenTrigger'] = 'second'
    advance(env, t, '.36', refresh=True, settled=True)
    state = env.store.read()
    account = state['instances'][iid]['account']
    assert state['settlementRefreshEpoch'] == state['walletEpoch']
    assert account['step'] == step+1 and account['lastAttempt'] == 'fixture-market'
    assert not account['pending'] and env.transport.posts == 1
    advance(env, t+SECOND, '.36', settled=True)
    advance(env, t+2*SECOND, '.52', refresh=True, settled=True)
    assert env.transport.posts == 1 and 'settlementRefreshEpoch' not in env.store.read()
    advance(env, t+3*SECOND, '.42', settled=True)
    state = env.store.read()
    order = next(v for k,v in state['orders'].items() if k != oid)
    assert order['decisionUs'] == t+3*SECOND and order['side'] == 'DOWN'
    assert order['nominalAmount'] == str(2**(step+1)) and env.transport.posts == 2
    span = dict(startUs=START+300*SECOND, endUs=START+600*SECOND)
    events = audit_history.report(env.store, span)['slots'][0]['events']
    assert any(e.get('code') == 'settlement_wait' and '机会保留' in e['message'] for e in events)
    assert not any(e['type'] == 'RISK_REJECTED' for e in events)
    packet = client_comparison.report(env.store, span)
    assert any(e['decisionTrace'].get('reasonCode') == 'settlement_wait' for e in packet['observations'])
    info = next(iter(packet['orders'].values()))['comparisonContext']['follow']
    assert info['roundIndex'] == 2 and info['waits']['settlementUs'] == 2*SECOND
    assert 'previousOutcome' not in info
    full = client_comparison.report(env.store, dict(span, startUs=START))
    later = max(full['orders'].values(), key=lambda o: o['decisionUs'])['comparisonContext']['follow']
    assert later['previousOutcome'] == 'filled' and later['previousMarketStartUs'] == START
    assert later['previousResolvedUs'] == later['previousAvailableUs'] == later['availableUs'] == t
    assert next(iter(full['positions'].values()))['labelReceivedUs'] == t


def veto(env, final):
    if final:
        orig = env.transport.prepare
        def move(order):
            env.feed.value['books']['DOWN']['asks'] = [['.53','10000']]
            return orig(order)
        env.transport.prepare = move
        advance(env, NOW)
        env.transport.prepare = orig
    else:
        original = env.engine.enqueue
        def move(action, order_id=None):
            if action == 'submit':
                env.feed.value['books']['DOWN']['asks'] = [['.53','10000']]
            return original(action, order_id)
        env.engine.enqueue = move
        advance(env, NOW)
        env.engine.enqueue = original
    assert env.transport.posts == 0
    old = next(iter(env.store.read()['orders'].values()))
    assert old['rejectStage'] == ('SEND_GATE_REJECTED' if final else 'SIGN_GATE_REJECTED')
    return old


@pytest.mark.parametrize('final', [False, True])
@pytest.mark.parametrize('outcome', ['off','ack','unknown','pause','second_veto','fok'])
def test_book_recheck_has_one_new_intent_and_never_resends(env, final, outcome):
    iid = start(env, localBookRecheck=outcome != 'off')
    old = veto(env, final)
    if outcome == 'pause':
        env.engine.pause()
        env.engine.enable('开启真实交易')
    advance(env, NOW+SECOND, '.56')
    assert env.transport.posts == 0
    env.transport.fail_submit = outcome == 'unknown'
    if outcome == 'fok':
        def reject(order):
            env.transport.posts += 1
            return dict(rejected=True, code='fok_not_filled')
        env.transport.submit = reject
    if outcome == 'second_veto':
        original = env.transport.prepare
        def block(order):
            env.feed.value['books']['DOWN']['asks'] = [['.56','10000']]
            return original(order)
        env.transport.prepare = block
    advance(env, NOW+2*SECOND)
    advance(env, NOW+3*SECOND, refresh=True)
    state = env.store.read()
    assert not state['instances'][iid].get('unsentRecheck')
    assert state['instances'][iid]['account']['step'] == 0
    if outcome in ('off','pause'):
        assert len(state['orders']) == 1 and not env.transport.posts
        return
    assert len(state['orders']) == 2
    new = next(v for k,v in state['orders'].items() if k != old['id'])
    assert new['retryOf'] == old['id'] and new['decisionId'] != old['decisionId']
    assert new['status'] == {'ack':'ACKNOWLEDGED','unknown':'UNKNOWN'}.get(outcome,'REJECTED')
    assert env.transport.posts == int(outcome != 'second_veto')
    if outcome == 'ack':
        env.engine.apply_report(new['id'], dict(terminal=True, fills=[fill(quantity='2.5')], originalQuantity='2.5'))
        study = entry_motion.report(env.store.path, iid)
        assert study['count'] == 1 and study['recent'][0]['status'] == '已成交待结算'


@pytest.mark.parametrize('case,expected_calls,success', [
    ('slow',4,True), ('timeout',4,True), ('twice',4,False), ('both',2,False),
    ('cached',2,False), ('jump',2,False), ('conflict',2,False), ('expired',2,False),
])
def test_rapid_clock_check_never_certifies_bad_sample(env, monkeypatch, case, expected_calls, success):
    time = Time(0)
    feed = marketdata.Feed(env.core, env.store, time_basis=time.clock)
    feed.clock_http = object()  # sample() is fully stubbed
    feed.clock = dict(time.clock.calibrate(time.measure(0)), nextSampleSeconds=15)
    time.advance((46 if case == 'expired' else 16)*SECOND)
    if case == 'jump':
        time.wall += SECOND
    calls = []

    async def sample(client, source, url, **kwargs):
        calls.append(source)
        if len(calls) > 2:
            # The failed sample must not restart the trusted timestamp or recovery count.
            assert time.clock.sample_id == 1 and feed.clock['atUs'] == NOW
        failed = (len(calls) <= 2 or case == 'twice') and (source == 'binance' or case == 'both')
        if failed and case == 'timeout':
            return dict(source=source, status='unavailable', failureCode='timeout')
        status = ('cached' if case == 'cached' else 'slow') if failed else 'ok'
        offset = SECOND if case == 'conflict' and failed else 0
        return dict(source=source, status=status, offsetLowerUs=offset-100000, offsetUpperUs=offset+100000)

    async def skip(seconds):
        pass

    monkeypatch.setattr(marketdata, 'sample', sample)
    monkeypatch.setattr(asyncio, 'sleep', skip)
    asyncio.run(feed._clock())
    assert len(calls) == expected_calls and time.clock.sample_id == 2
    assert (feed.clock['status'] == 'synced') == success
    assert bool(feed.clock.get('rapidRecheck')) == (expected_calls == 4)


def test_legacy_history_distinguishes_stale_balance_from_loss_limit(env):
    with env.store.transaction():
        env.store.event('RISK_REJECTED', at_us=NOW, reasons=['可用余额尚未核对或已过期','private-example'])
        env.store.event('RISK_REJECTED', at_us=NOW+SECOND, reasons=['UTC当日净亏损投影 15U 超过上限 10U'])
    span = dict(startUs=START, endUs=START+300*SECOND)
    events = audit_history.report(env.store, span)['slots'][0]['events']
    events = [e for e in events if e['type'] == 'RISK_REJECTED']
    assert '余额快照已失效' in events[0]['message'] and '日亏上限' in events[1]['message']
    assert 'private-example' not in str(events)


def test_worker_expedites_once_even_when_earlier_wallet_read_is_in_flight(env):
    first, release, second = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def wallet():
        calls.append(True)
        if len(calls) == 1:
            first.set()
            assert release.wait(3)
        else:
            second.set()
        return dict(balance='200', allowance='200', atUs=NOW, status='已核对')

    env.transport.wallet = wallet
    worker = Worker(env.engine, env.feed)
    worker.start()
    try:
        assert first.wait(2)
        with env.store.transaction() as state:
            env.engine._invalidate_wallet(state)
            state['settlementRefreshEpoch'] = state['walletEpoch']
        release.set()
        assert second.wait(2)  # Normal five-second cadence would miss this.
        drain(env.engine)
        assert len(calls) == 2 and 'settlementRefreshEpoch' not in env.store.read()
        assert env.store.control_events(('WALLET_SAMPLE_SUPERSEDED',), limit=1)
    finally:
        release.set()
        worker.close()
