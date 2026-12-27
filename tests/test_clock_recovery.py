"""Exercise the clock interlock with synthetic balances, feeds and order transport."""

from copy import deepcopy

import pytest

from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.diagnostics import report
from conftest import NOW, activate, drain, snapshot
from test_application_clock import Time, calibrated_feed


def start(env, shift=450_000):
    time = Time(offset=7_300_000)
    feed = calibrated_feed(env, time)
    key = activate(env, live=True, sizing='martin11')
    with env.store.transaction() as state:
        a = state['instances'][key]['account']
        a.update(step=1, cyclePnl='-2', cycleTrades=1, attempted=['prior'])
    time.advance(1_000_000)
    feed.clock = time.clock.calibrate(time.measure(offset=7_300_000+shift))
    assert feed.clock['anchorDeltaUs'] == shift
    env.engine.tick()
    return time, feed, key


def update(env, time, feed, *, success=True, wallet=True, step=1_000_000, measure=True):
    time.advance(step)
    now = feed.now_us()
    if measure:
        sample = time.measure(offset=now-time.wall)
        if not success:
            sample.update(reason='unavailable', status='unreliable')
        feed.clock = time.clock.calibrate(sample)
    snap = snapshot(now=now)
    feed.books, feed.spot, feed.fee = snap['books'], snap['feed']['spot'], snap['fee']
    for item in (*feed.books.values(), feed.spot):
        item.update(clockGeneration=feed.clock['generation'])
    if wallet:
        env.engine.sync_wallet()


@pytest.mark.parametrize('shift', [450000, -450000, 999999, -999999])
def test_small_correction_preserves_authorization_and_rechecks_before_next_signal(env, shift):
    time, feed, key = start(env, shift)
    engine = env.engine
    before = deepcopy(env.store.read()['instances'][key]['account'])
    assert engine.live_enabled and engine.clock_hold.count == 1
    assert report(engine)['clock']['anchorDeltaUs'] == shift
    assert report(engine)['liveControl']['clockHold']['required'] == 2
    update(env, time, feed, measure=False)
    engine.tick()
    assert engine.clock_hold.count == 1
    assert not engine.state()['readiness']['canEnable']
    with pytest.raises(Rejected, match='连续两次'):
        engine.enable('开启真实交易')
    update(env, time, feed)
    engine.tick()
    assert engine.clock_hold is None and engine.live_enabled
    assert env.store.read()['instances'][key]['account'] == before
    assert {e['type'] for e in env.store.events()} >= {'LIVE_CLOCK_SUSPENDED', 'LIVE_CLOCK_RESUMED'}
    update(env, time, feed)
    engine.tick()
    drain(engine)
    assert env.transport.posts == env.transport.prepares == 0  # Old first opportunity cannot be replayed.


@pytest.mark.parametrize('shift', [1000000, -1000000, 8000000])
def test_large_step_requires_human_enable_even_after_repeated_good_samples(env, shift):
    time, feed, key = start(env, shift)
    for _ in range(3):
        update(env, time, feed)
        env.engine.tick()
    assert not env.engine.live_enabled and not env.engine.clock_hold
    stop = report(env.engine)['liveControl']['current']
    assert stop['code'] == 'clock_reanchored' and stop['clockStopReason'] == 'large_step'
    assert stop['anchorDeltaUs'] == shift
    assert env.store.read()['instances'][key]['account']['step'] == 1
    assert env.transport.posts == 0


@pytest.mark.parametrize('condition', ['wallet', 'stale_book', 'old_generation', 'old_spot', 'old_fee', 'external', 'pending'])
def test_two_samples_are_insufficient_without_new_account_market_and_order_evidence(env, condition):
    time, feed, key = start(env)
    update(env, time, feed, wallet=condition != 'wallet')
    if condition == 'stale_book':
        feed.books['DOWN']['sourceUs'] = NOW-5_000_000
    if condition == 'old_generation':
        feed.books['UP']['clockGeneration'] -= 1
    if condition == 'old_spot':
        feed.spot['clockGeneration'] -= 1
    if condition == 'old_fee':
        feed.fee['atUs'] = NOW
    if condition == 'external':
        with env.store.transaction() as state:
            state['wallet']['externalOrders'] = ['external']
    if condition == 'pending':
        with env.store.transaction() as state:
            state['orders']['o'] = dict(id='o', status='ACKNOWLEDGED', instanceId=key, reserve='1')
    env.engine.tick()
    assert env.engine.clock_hold.count == 2
    assert env.engine.live_enabled and env.transport.prepares == 0
    if condition == 'pending':
        with env.store.transaction() as state:
            state['orders']['o'].update(status='REJECTED', reserve='0')
    update(env, time, feed)
    env.engine.tick()
    assert env.engine.live_enabled and not env.engine.clock_hold
    assert env.transport.posts == 0


@pytest.mark.parametrize('condition,code', [('manual','user_pause'), ('unknown','unknown_order'), ('risk','recovery_risk')])
def test_revocation_is_final_even_when_evidence_recovers(env, condition, code):
    time, feed, key = start(env)
    if condition == 'manual':
        env.engine.pause()
    if condition == 'unknown':
        with env.store.transaction() as state:
            state['orders']['o'] = dict(id='o', status='UNKNOWN', instanceId=key, reserve='1')
    if condition == 'risk':
        with env.store.transaction() as state:
            state['config']['maxOrder'] = '1'
    for _ in range(3):
        update(env, time, feed)
        env.engine.tick()
    assert not env.engine.live_enabled and not env.engine.clock_hold
    assert report(env.engine)['liveControl']['current']['code'] == code
    assert env.transport.posts == env.transport.prepares == 0


def test_failed_measurement_resets_progress_even_without_changing_anchor(env):
    time, feed, _ = start(env)
    for ok, count in [(False,0), (True,1), (False,0), (True,1), (True,2)]:
        update(env, time, feed, success=ok)
        env.engine.tick()
        assert (env.engine.clock_hold.count if env.engine.clock_hold else 2) == count
    assert not env.engine.clock_hold and env.engine.live_enabled
    assert env.transport.posts == 0


def test_transient_calibration_failure_without_reanchor_then_new_opportunity(env):
    time = Time()
    feed = calibrated_feed(env, time)
    activate(env, live=True)
    update(env, time, feed, success=False)
    env.engine.tick()
    assert env.engine.live_enabled and env.engine.clock_hold.count == 0
    for _ in range(2):
        update(env, time, feed)
        for book in feed.books.values():
            book['asks'] = []
        env.engine.tick()
    assert not env.engine.clock_hold and env.engine.live_enabled
    update(env, time, feed)
    env.engine.tick()
    drain(env.engine)
    assert env.transport.posts == 1


def test_audit_distinguishes_clock_from_missing_candles_and_restored_state(env):
    from arbitrage_live_v2 import audit_history
    time, feed, key = start(env)
    update(env, time, feed)
    feed._repair_started = 1
    env.engine.tick()
    assert env.engine.clock_hold.stage == 'candles'
    assert env.engine.clock_hold.count == 2
    feed._repair_started = None
    update(env, time, feed)
    env.engine.tick()
    report = audit_history.report(env.store, dict(startUs=NOW, endUs=feed.now_us()+1, view='entry'))
    stages = {e.get('recoveryStage') for slot in report['slots'] for e in slot['events']}
    assert {'clock', 'candles', 'resumed'} <= stages
    assert env.store.read()['instances'][key]['account']['step'] == 1 and not env.transport.posts


@pytest.mark.parametrize('cause', ['missing_generation', 'offset_limit'])
def test_clock_loss_distinguished_from_time_jump(env, cause):
    from arbitrage_live_v2 import audit_history
    time, feed, _ = start(env)
    time.advance(1_000_000)
    if cause == 'missing_generation':
        feed.clock['generation'] = 0
    else:
        feed.clock.update(reason='offset_limit', status='unreliable')
    env.engine.tick()
    stop = report(env.engine)['liveControl']['current']
    assert stop['clockStopReason'] == cause and 'anchorDeltaUs' not in stop
    at = stop['atUs']
    result = audit_history.report(env.store, dict(startUs=at, endUs=at+1, view='control'))
    assert result['slots'][0]['events'][-1]['message'] == stop['message']
    assert not env.engine.live_enabled and not env.transport.posts
