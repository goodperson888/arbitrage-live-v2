"""Synthetic books and transports only. No account or network access."""
import asyncio
from types import SimpleNamespace

import pytest

from arbitrage_live_v2 import audit_history, entry_audit, liquidity_guard, order_ledger
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.marketdata import MINUTE
from arbitrage_live_v2.sdk_metadata import MetadataConflict
from conftest import NOW, START, activate, drain, placed
from test_candle_recovery import row, seed


def test_watch_repairs_without_ws_and_coalesces_racing_repair(env):
    feed = seed(env, START)
    target = START + MINUTE
    feed.stop_event = asyncio.Event()
    feed.now_us = lambda: target + 2_100_000
    feed.time_basis = SimpleNamespace(generation=1, view=lambda *a, **k: dict(status='synced', uncertaintyUs=1000))
    calls = []

    async def get(url, params):
        calls.append(params)
        await asyncio.sleep(0)
        feed.stop_event.set()
        return [row(target)]

    async def race():
        feed.get = get
        task = asyncio.create_task(feed._candle_watch())
        await asyncio.sleep(0)
        assert calls, 'must have started before any WS message'
        await asyncio.gather(task, feed._catch_up(1, target))

    asyncio.run(asyncio.wait_for(race(), timeout=2))
    assert len(calls) == 1 and feed.features.state.last_end[1] == target
    assert feed.candle_repair['status'] == 'repaired'


@pytest.mark.parametrize('outcome', ['verified', 'failed', 'conflict', 'blocked'])
def test_one_recheck_before_signing(env, monkeypatch, outcome):
    real_prepare = env.transport.prepare
    calls = []

    def prepare(order):
        if not order.get('_requireFreshMetadata') or outcome == 'conflict':
            raise MetadataConflict({'tickSize': dict(cached='0.001', expected='0.01')})
        return real_prepare(order)

    def warm(market):
        calls.append(market['conditionId'])
        if outcome == 'failed':
            raise TimeoutError('DO_NOT_EXPORT')
        if outcome == 'blocked':
            env.engine.clock = lambda: NOW + 2_100_000

    monkeypatch.setattr(env.transport, 'prepare', prepare)
    monkeypatch.setattr(env.transport, 'warm_market', warm, raising=False)
    _, key = placed(env, sizing='martin11')
    state = env.store.read()
    order = state['orders'][key]
    assert order['metadataReview']['result'] == outcome and len(calls) == 1
    assert 'metadataRefreshUs' in order['executionTiming']['durations']
    assert env.transport.posts == env.transport.prepares == int(outcome == 'verified')
    assert state['instances'][state['active']]['account']['step'] == 0
    if outcome != 'verified':
        assert order['status'] == 'REJECTED' and order['reserve'] == '0'
        assert 'DO_NOT_EXPORT' not in str(order)
    env.store.verify_events()


@pytest.mark.parametrize('mode,stage,blocked', [
    ('both', 'sign', True), ('both', 'send', True), ('final', 'send', True),
    ('final', 'sign', False), ('entry', 'send', False), ('entry', 'stale', True),
    ('entry', 'price', True), ('entry', 'fee', True), ('entry', 'wallet', True),
])
def test_depth_switch_does_not_weaken_hard_checks(env, monkeypatch, mode, stage, blocked):
    activate(env)
    env.engine.configure(dict(depthReview=mode))
    env.engine.sync_wallet()
    env.engine.enable('开启真实交易')
    original = env.engine._send_review

    def review(state, order, snap, now, *, final=False):
        if final == (stage != 'sign'):
            book = snap['books'][order['side']]
            book['asks'] = [['.51' if stage == 'price' else '.40', '0.1']]
            if stage == 'stale':
                book['sourceUs'] = book['receivedUs'] = now - 5_000_000
            if stage == 'fee':
                snap['fee']['rate'] = '0.09'
            if stage == 'wallet':
                state['wallet']['balance'] = '0'
        return original(state, order, snap, now, final=final)

    monkeypatch.setattr(env.engine, '_send_review', review)
    env.engine.tick(now=NOW)
    drain(env.engine)
    order, = env.store.read()['orders'].values()
    assert env.transport.posts == int(not blocked)
    if blocked:
        assert order['rejectStage'] == ('SIGN_GATE_REJECTED' if stage == 'sign' else 'SEND_GATE_REJECTED')
        assert order['localDepth']['availableShares'] == ('0' if stage == 'price' else '0.1')
        assert 'recognitionToBlockUs' in order['executionTiming']['durations']
        assert 'recognitionToSendUs' not in order['executionTiming']['durations']
        report = entry_audit.public_report(env.store)['executionResults'][0]
        assert report['recognitionToBlockUs'] >= 0
        assert report['localDepth']['availableShares'] == order['localDepth']['availableShares']
    elif mode == 'entry':
        assert order['sendLiquidity']['advisoryOnly'] and not order['sendLiquidity']['allowed']


def test_defaults_and_incompatible_settings():
    assert liquidity_guard.policy({})['depthReview'] == 'both'
    for value in ('invalid', 'entry', 'final'):
        with pytest.raises(Rejected):
            liquidity_guard.normalize_options({}, dict(depthReview=value, depthHeadroomEnabled=True))


def test_history_never_counts_local_reject_or_unknown_as_venue_kill(env):
    with env.store.transaction() as s:
        for k in ('old', 'new', 'sent', 'unknown', 'legacy', 'unconfirmed'):
            s['orders'][k] = dict(id=k, createdUs=NOW, status='REJECTED', confirmedQuantity='0')
        env.store.event('SIGN_GATE_REJECTED', orderId='old', reasons=['限价内完整预算深度不足'])
        s['orders']['new']['rejectStage'] = 'PREPARE_REJECTED'
        s['orders']['sent']['rejectionCode'] = 'fok_not_filled'
        s['orders']['unknown'].update(status='UNKNOWN', remoteId='ambiguous')
        s['orders']['unconfirmed'].update(status='SUBMITTING')
    stats = order_ledger.query(env.store.path, {})['executionStats']
    assert stats['local'] == 2 and stats['uncertain'] == 3
    assert stats['venue'] == stats['venueZero'] == stats['fokZero'] == 1
    event = audit_history._event(NOW, 'PREPARE_REJECTED', dict(
        reasons=['预热市场参数与当前费用或tick不一致'],
        metadataReview=dict(result='conflict', differences=dict(tickSize=dict(cached='.01', expected='.001'),
                                                                private='SECRET')),
        executionTiming=dict(durations=dict(recognitionToBlockUs=123, private='SECRET'))), None)
    assert 'SECRET' not in str(event) and event['code'] == 'metadata' and event['recognitionToBlockUs'] == 123


def test_send_reader_keeps_old_unknown_open_positions_and_predecessor(env):
    from arbitrage_live_v2 import risk
    owner = activate(env)
    with env.store.transaction() as s:
        for k in ('unknown', 'position', 'previous', 'candidate'):
            s['orders'][k] = dict(id=k, instanceId=owner, status='REJECTED', reserve='0')
        s['orders']['unknown'].update(status='UNKNOWN', reserve='1.5')
        s['orders']['candidate'].update(status='INTENT', reserve='2', retryOf='previous')
        s['orders']['position'].update(status='FILLED')
        s['positions']['position'] = dict(id='position', orderId='position', instanceId=owner, status='OPEN', cost='3')
        for i in range(110):
            k = str(i)
            s['orders'][k] = dict(id=k, instanceId=owner, status='REJECTED', reserve='0')
    original = env.store.read()
    with env.store.transaction(review_key='candidate') as current:
        assert set(current['orders']) == {'unknown', 'position', 'previous', 'candidate'}
        assert risk.reserved(current) == risk.reserved(original) == 3.5
        assert risk.position_cost(current) == risk.position_cost(original) == 3
        assert risk.project(current, current['instances'][owner], NOW, '2', order_id='candidate') == risk.project(
            original, original['instances'][owner], NOW, '2', order_id='candidate')
    assert env.store.read() == original


def test_manual_order_always_rechecks_full_depth(env):
    _, key = placed(env)
    order = env.store.read()['orders'][key]
    order['manualTest'] = True
    for final in (False, True):
        with pytest.raises(Rejected, match='深度不足'):
            liquidity_guard.review_depth(dict(asks=[['.4', '.01']]), order, env.feed.value['fee'],
                                         dict(depthReview='entry'), final=final, ask_min=.3)


def test_fresh_ledger_keeps_original_fok_when_only_size_drops(env, monkeypatch):
    owner = activate(env, sizing='martin11', live=True)
    assert env.engine.state()['executionPolicy']['depthReview'] == 'entry'
    monkeypatch.setattr(env.engine, 'enqueue', lambda *args: None)
    env.engine.tick(now=NOW)
    order, = env.store.read()['orders'].values()
    assert order['executionPolicy']['orderType'] == 'FOK'
    for book in env.feed.value['books'].values():
        book['asks'] = [['.4', '.01']]
    env.transport.submit = lambda request: dict(rejected=True, code='fok_not_filled')
    env.engine._submit(order['id'])
    state = env.store.read()
    result = state['orders'][order['id']]
    assert result['rejectionCode'] == 'fok_not_filled' and result['reserve'] == '0'
    assert result['sendLiquidity']['advisoryOnly'] and not result['sendLiquidity']['allowed']
    evidence = result['comparisonEvidence']['submissionSnapshot']['fullBudgetQuote']
    assert evidence['fullBudgetAvailable'] is False and 'quantity' not in evidence
    assert result['execution'] == order['execution'] and result['cap'] == order['cap']
    assert state['instances'][owner]['account']['step'] == 0
    assert env.transport.prepares == 1


def test_existing_config_and_legacy_headroom_stay_strict(env):
    with env.store.transaction() as s:
        s['config'].pop('depthReview')
    activate(env)
    assert env.engine.state()['executionPolicy']['depthReview'] == 'both'
    env.engine.configure(dict(depthReview='entry'))
    env.engine.configure(dict(depthHeadroomEnabled=True))
    policy = env.engine.state()['executionPolicy']
    assert policy['depthHeadroomEnabled'] and policy['depthReview'] == 'both'
    assert not env.engine.live_enabled
