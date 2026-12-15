"""Offline replay of a direction before a clock suspension. No venue or data directory."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from arbitrage_live_v2 import availability, diagnostics, incident, time_sync
from arbitrage_live_v2.audit_history import report
from conftest import NOW, START, activate, snapshot

WINDOW = dict(startUs=START, endUs=START+300_000_000)
CHECKS = dict.fromkeys(('signal', 'idle', 'dedupe', 'time', 'cooldown'), 'passed')
SECRET = 'private-fixture-do-not-export'


def stale(env):
    owner = activate(env, 'martin11', live=True)
    snap = env.feed.value
    for rows in snap['data']['rows'].values():
        rows[0].update(direction='DOWN', flip='DOWN')
    for book in snap['books'].values():
        book.update(sourceUs=NOW-4_000_000, receivedUs=NOW-3_000_000, freshnessSource='market_stream')
    snap['feed'].update(askReceipts={'DOWN': dict(sourceUs=NOW-5_000_000, receivedUs=NOW-1000)},
                        bookVerification={'DOWN': dict(status='blocked', atUs=NOW-2000, reasonCode='request',
                                                       failureCode='timeout', rttUs=1200001, error=SECRET)})
    snap['health']['polymarket_book'] = dict(status='connected', lastPongUs=NOW-500, message=SECRET)
    env.engine.tick(snap, NOW)
    return owner


def test_down_before_clock_hold_is_separate_and_no_send(env):
    owner = stale(env)
    sync = env.feed.value['feed']['timeSync']
    sync.update(status='unreliable', reason='unavailable', samples=[dict(source='binance', status='unavailable',
                failureCode='timeout', rttUs=1800000, error=SECRET),
                dict(source='clob', status='ok', rttUs=34000, offsetUs=-13000)])
    env.engine.tick(now=NOW+1_000_000)
    value = report(env.store, WINDOW)
    group, = value['blockedSignals']
    assert group['side'] == 'DOWN' and len(group['reasons']) == 2 and group['records'] == 2
    assert not group['laterAttempt'] and not group['laterSubmission']
    slot, = value['slots']
    first = slot['events'][group['eventIndex']]
    assert first['code'] == 'probe' and 'DOWN' in slot['highlight'] and '校时' not in slot['highlight']
    net = first['network']
    assert net['ws']['lastPongAgeUs'] == 500
    down = net['books']['DOWN']
    assert down['fresh'] is False and down['sourceAgeUs'] == 4000000 and down['receivedAgeUs'] == 3000000
    assert down['stream']['receivedAgeUs'] == 1000 and down['rest']['failureCode'] == 'timeout'
    assert down['rest']['rttUs'] == 1200001
    hold = next(e for e in slot['events'] if e['type'] == 'LIVE_CLOCK_SUSPENDED')
    assert hold['time'] != first['time'] and hold['clock']['reason'] == 'unavailable'
    assert hold['clock']['samples'][1]['offsetUs'] == -13000
    assert value['hourly'][0]['clock'] == 1 and value['hourly'][0]['enabled'] == 2
    assert value['hourly'][0]['books'] == value['hourly'][0]['ready'] == 0
    assert diagnostics.clock_events(env.store)[0]['clock'] == hold['clock']
    assert SECRET not in json.dumps(value)
    assert env.transport.posts == env.transport.prepares == 0
    assert env.store.read()['instances'][owner]['account']['step'] == 0
    assert not env.store.read()['probes']
    env.store.verify_events()


def test_signal_appears_while_fee_wait_continues_and_later_stages_are_correlated(env):
    owner = activate(env, live=True)
    snap = env.feed.value
    snap['fee'] = None
    for rows in snap['data']['rows'].values():
        rows[0]['direction'] = rows[0]['flip'] = None
    env.engine.tick()
    snap['data'] = snapshot()['data']
    env.engine.tick(now=NOW+1_000_000)
    env.engine.tick(now=NOW+2_000_000)
    with env.store.transaction():
        env.store.event('ATTEMPT', at_us=NOW+3_000_000, mode='live', side='UP', instanceId='other')
        env.store.event('ATTEMPT', at_us=NOW+3_000_000, mode='observe', side='UP', instanceId=owner)
    item, = report(env.store, WINDOW)['blockedSignals']
    assert item['reasons'] == ['费率不可用'] and not item['laterAttempt'] and item['records'] == 1
    with env.store.transaction():
        env.store.event('ATTEMPT', at_us=NOW+4_000_000, mode='live', side='UP', instanceId=owner)
        env.store.event('ORDER_SUBMITTING', at_us=NOW+5_000_000, comparisonEvidence=dict(instanceId=owner, side='UP'))
    item, = report(env.store, WINDOW)['blockedSignals']
    assert item['laterAttempt'] and item['laterSubmission']
    assert report(env.store, dict(WINDOW, view='entry'))['blockedSignals'] is None


@pytest.mark.parametrize('bad', ['time', 'signal', 'dedupe', 'idle', 'cooldown', 'ema', 'first_expired'])
def test_ineligible_checks_dont_count(bad):
    data = dict(mode='live', side='DOWN', code='probe', strategyChecks=dict(CHECKS, **{bad: 'unmet'}))
    assert not incident.blockers(data, [dict(id='book_DOWN', passed=False)], False)
    data.update(strategyChecks=CHECKS, mode='observe')
    assert not incident.blockers(data, [dict(id='clock', passed=False)], True)
    data.update(mode='live', preflight=[dict(allowed=False, minimumWarning=True, code='minimum', side='DOWN')])
    assert not incident.public_blocks(data)


@pytest.mark.parametrize('offset,who,config,matched', [(0,'one','cfg',True), (1,'one','cfg',False),
                                                        (0,'two','cfg',False), (0,'one','other',False)])
def test_legacy_evidence_only_from_same_tick_instance_config(env, offset, who, config, matched):
    with env.store.transaction():
        env.store.event('ENTRY_CHECK', at_us=NOW, code='probe', side='DOWN', mode='live', instanceId='one',
                        configHash='cfg', strategyChecks=CHECKS, preflight=[dict(side='DOWN', allowed=False, code='book')])
        env.store.observe(NOW+offset, dict(snapshot(), instanceId=who, configHash=config, reason=SECRET))
    value = report(env.store, WINDOW)
    row = value['slots'][0]['events'][value['blockedSignals'][0]['eventIndex']]
    assert '旧版' in value['blockedSignals'][0]['reasons'][0]
    assert ('network' in row) == matched and SECRET not in json.dumps(value)
    if matched:
        assert row['network']['fromCache'] and 'fresh' not in row['network']['books']['DOWN']
    assert value['hourly'][0]['sampled'] == 0


def test_partial_hours_gaps_and_duplicate_seconds(env):
    cfg = env.store.read()['config']
    with env.store.transaction():
        for at in (START-1000000, START, START+2000000):
            availability.record(env.store.db, at, snapshot(now=at), cfg, True, True)
        availability.record(env.store.db, START, dict(snapshot(now=START), books={}), cfg, False, True)
    h1, h2 = availability.hourly(env.store.db, START-2000000, START+3000000)
    assert [h1[k] for k in ('seconds','sampled','books','enabled','ready')] == [2,1,1,1,1]
    assert [h2[k] for k in ('seconds','sampled','books','clock','enabled','ready')] == [3,2,1,2,1,1]


def test_recovery_and_clock_evidence_sanitized(env):
    with env.store.transaction():
        env.store.event('PUBLIC_FEED_RECOVERY_RESULT', at_us=NOW, source='automatic', reasonCode='stream_lag',
                        result='recovered', durationMs=5678, reason=SECRET)
        env.store.event('LIVE_CLOCK_SUSPENDED', at_us=NOW+1, clockEvidence=dict(reason=SECRET,
                        samples=[dict(source='clob', status=SECRET, error=SECRET)]))
        env.store.event('LIVE_CLOCK_RESUMED', at_us=NOW+1001, sinceUs=NOW+1)
    value = report(env.store, dict(WINDOW, view='feed'))
    recovery, hold, resumed = value['slots'][0]['events']
    assert '卖盘' in recovery['message'] and recovery['durationUs'] == 5678000
    assert resumed['durationUs'] == 1000 and SECRET not in json.dumps(value)
    assert 'reason' not in hold['clock']


def test_clock_error_retains_rtt_and_rebuild_does_not_inherit_measurement():
    async def fail(*args, **kwargs):
        raise TimeoutError(SECRET)
    mono = iter([1000, 3001000])
    v = asyncio.run(time_sync.sample(SimpleNamespace(get=fail), 'clob', '', monotonic_ns=lambda: next(mono)))
    assert v['rttUs'] == 3000 and v['failureCode'] == 'timeout'
    assert incident.clock(dict(resetPending=True, samples=[v]), NOW) == dict(status='unsynced', reason='rebuilding')
